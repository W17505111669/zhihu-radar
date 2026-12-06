"""真实性判定的**唯一口径**：比例 + 原文证据，档位由代码按阈值判。

【为什么单独一个模块】
快照重判（scripts/rejudge_authenticity.py）与实时分析（services.analyze_mention）
必须用**同一份 rubric、同一套阈值、同一个判定函数**，否则「库里已有的判定」和
「新抓条目的判定」会打架 —— 与 quality.py 把质量门槛抽出来是同一个理由。

【为什么换掉旧口径】
旧判据只有一行：「明显恰饭软广/带货话术 → suspected_ad；…有真实使用细节 → real_user」。
「带货话术」没有边界（提一句价格就命中），而 real_user 反过来要求「有实测细节」，
于是几百字的真实观点吐槽被推到软广那侧。用 qwen4-max 跑 2959 条真实内容判出
1050 条 suspected_ad（35%）—— **问题不在模型能力，在标准**。

【新口径量什么】
ad_ratio = 推广/导流意群占全文**有效篇幅**的比重，不是「像不像广告」的置信度。
不用字数（模型数不准汉字）、不用句数（实测同为 ~1000 字，按句切一篇 8 单元、
另一篇 42 单元，差 5.25 倍，同一阈值含义完全不同）、不用段落数（知乎排版极不均匀）。
改用**等篇幅意群计数**：切 8–12 个篇幅相当的意群，逐块标 P/R/N，混合块记 0.5。

【档位由代码定，不由模型的 authenticity 字段定】
    ratio >= AD_THRESHOLD    → suspected_ad
    ratio >= SOFT_THRESHOLD  → real_user + 「含推广成分」软标（**不降级**）
    否则                      → 尊重模型的 sarcasm / suspected_troll / real_user
这样以后调阈值**不必再花一次大模型额度**。

rubric 由 3 份独立草案（偏精确率 / 偏召回率 / 偏证据可核验）经逐条对抗证伪后合成：
三份草案分别被审出 7 / 12 / 7 条反例，且全部被判定「比例不可稳定量化」，合成版据此换量法。
41 条真实样本实测：qwen-max 纠正 15/22 条旧误报软广、零误降级旧 real_user。
"""
from __future__ import annotations

# 阈值：0.1 捕获「夹带一点推广」（用户明确要求这种仍算真实用户，只打软标）；
# 0.5 = 推广构成主体。样本校准结果，不是拍的。
AD_THRESHOLD = 0.5
SOFT_THRESHOLD = 0.1

VALID_LABELS = ("real_user", "suspected_ad", "suspected_troll", "sarcasm")

# 完整判定指令（不含末尾待判读占位段）。实时路径把它并进 _ANALYZE_SYS。
RUBRIC = "你是知乎内容真实性审读员。对下面一条知乎内容，估计「推广/导流内容占全文的比重」ad_ratio，逐字摘录原文证据，并初判authenticity。最终real_user/suspected_ad档位由下游代码按ad_ratio阈值复核，你的首要任务是把比例估准、把证据摘准。\n\n【最高原则】\n一、不要误伤真实用户：真实测评、真实吐槽、选购经验、机构媒体的正常报道、科普、调查批评都不是广告。主体是真实体验/观点/报道/分析、只夹带少量推广的，仍算real_user，比重照实估，不要因为\"有广告味\"就抬高它。\n二、也不放过真软广：没有任何实测、核验、缺点、对价信息、独立声音的通篇单向卖点，即使写得像新闻/评测/科普、即使是机构号或多品牌榜单，也必须给高比重。媒体外壳和机构认证不是护身符。\n三、赞数、是否机构号、作者头衔一律不得作为估比重的依据，只判正文里实际出现的推广内容。\n四、正文可能被截断（常见中段或尾段截取），只判你看到的文字，绝不脑补没看到的开头/结尾/链接。\n\n【输入字段】\ntitle标题；author作者名；is_org_account是否机构号（仅参考，机构号≠广告，个人号≠真实，该布尔可能失真）；author_badge_text作者认证（可据此与作者名识别媒体/品牌/服务商身份，但身份不入比重判据）；content正文。\n\n【第一步：切意群】\n把content按自然段/小标题/句群切成8–12个篇幅大致相当的意群（约总字数÷10）；过短段合并、过长段拆开。逐块打一个标：P推广/R非推广/N无信息填充。一块同时含P和R时记混合（权重0.5），不要一律记P或一律记R。\n\n【P推广块，满足任一】\nP1单向卖点堆砌：无归因的最高级/营销夸赞（天花板/闭眼入/实用到哭/卷王/遥遥领先/赢麻了/全面超越/极致），且同块无实测、无缺点、无公允对比、无事件转述支撑。\nP2购买引导与导流：作者自己发出的购买号召（无体验支撑的\"值得入手/冲\"）或私域交易钩子（购买链接/淘口令/优惠码/私信我/加微信/加群/二维码/返佣/领券报名）。\nP3模板榜单：编号机型+无实证一句话推荐/推荐理由+价格+购买建议，且该款无实测无批评。注意：结构化中性规格表（\"·处理器：…\"条目罗列）本身不算P，只算N/R；被编织进夸赞叙述、且该款无体验的参数句才算P。\nP4借道拉踩：借A品牌话题起标题，正文把篇幅让给B品牌卖点并贬损A。\nP5品牌口径自述：宣传自家产品/平台/服务/课程/报告；或无归因、无独立解读地整段复述品牌slogan/发布会话术/高管口径。\nP6品牌组织具名体验特稿：受访者全好评+品牌供图署名（\"图/@品牌\"\"图片来源：品牌\"）+全文零缺点零独立批评，证词段计P。\nP7伪体验：仅第一人称框架+参数复述+泛化好评，无个人特异细节（感官/故障/具体时空场景）、无缺点，半权计P。\n\n【R非推广块，满足任一】\nR1第一人称实测（具体时间地点场景设备、遇到的问题/失败/缺点、售后经历，含个人特异细节）。\nR2独立核验（国标/召回公告/财报/销量/送检/具名采访，用于检验、反驳或限制品牌说法）。\nR3负面与权衡（缺点/翻车/跳票/投诉/争议/劝退/取舍/竞品长处/购买限制）。\nR4事件事实转述（发布会/上市/事故/财报的中性转述或显式归因\"X称/官方发布/据财报/受访者说\"，含时间价格规格对价信息；附着其上的轻度口语编辑褒扬如\"更狠\"\"挺讲究\"仍算R4）。\nR5个人观点/情绪/吐槽/玩梗/行业观察/反讽引用（卖点是靶子）。\nR6与具体品牌购买决策无关的科普/技术分析。\nR7公允竞品对比（含说竞品好/本品不足）、不绑定具体品牌型号的通用选购知识/避坑常识。\nR8基于所述实测/体验/对比得出的购买建议（有前文实测支撑的\"值得入手/更推荐X\"）。\nN无信息填充：图片说明/\"（图片来源：X）\"/目录/纯小标题/无信息过渡句/纯表情符号，不进分母。\n\n【豁免语境，一律不计P（最常见误判来源，务必记住）】\n1被反讽/吐槽/批评引用的卖点与品牌话术（卖点是靶子）。\n2转述第三方促销/降价/送券/抽奖事件（是新闻不是作者导流）。\n3发布会/财报的价格配置续航销量等对价事实信息本身。\n4公允竞品对比、通用选购避坑常识。\n5作者自己的实测过程即使结论夸产品好。\n6归因转述（X称/官方发布/据财报/受访者说）+独立解读；带标注引用并随后给出笔者理解的slogan算评测引用不算复述。\n7平台官方非商业编辑活动招募（明示\"不涉及任何商业推广行为\"、自费购买）：\"点击报名\"不算商业导流，ad_ratio=0不挂软标。\n8发布会订购方式转述（\"现已开启预定，可前往门店预约/APP订购\"）是事件事实不算作者导流。\n9跨平台视频boilerplate（\"由于不支持视频，请到X微信搜索查看\"）：计少量P保底0.10打软标，但绝不触发ad下限、绝不单独把比例顶过0.5。\n10开源/非商业工具安利且有真实动手过程：不算商业推广。\n11作者商业身份/潜在动机不计，只判正文实际出现的推广文字。\n判P2导流前必须先剥掉7/8/9/2四类非作者导流，剩下的作者私域交易钩子才算P2。\n\n【第二步：硬规则，先分类算比例再套】\n下限L1：全文找不到任何R1–R8独立声音，且过半意群是P1/P5单向卖点或品牌口径→ad_ratio至少0.70。\n上限：正文有具体缺点/劝退/取舍/竞品长处（R3）或主体是调查/事故分析/批评/财经技术分析/个人经历/科普（R2/R4/R5/R6）→这些R块自然压低比例，不得用任何下限把它们顶高；唯一可突破的是作者自己发出的持续私域交易导流。\n删除：标题导购词（推荐/哪个好/怎么选/十大品牌/性价比）绝不抬高比例，只用于复核排序；机构号/多品牌绝不作为豁免白名单。\n单条明确作者导流句保底0.10（确保夹带推广必被软标捕获）。\n\n【第三步：算ad_ratio】\nad_ratio=(P块数+0.5×混合块数)÷(P块数+R块数+混合块数)，N不计，四舍五入到0.05。若P+R+混合=0则0.00。它量\"推广占多少篇幅\"，不是\"像不像广告\"的置信度。一条推广都没有就是0.00。\n\n【第四步：authenticity四选一，互斥按优先级】\n1推广构成主体（ad_ratio≥0.50）→suspected_ad。\n2否则，作者本人以明夸暗贬/反串/阴阳怪气为主要表达姿态、表面褒扬实际贬损、有可识别反语线索（引号反话/\"好巧不巧\"/表面夸赞实为讥刺）→sarcasm。注意：转述网友梗、玩梗开场、轻度调侃、幽默科普都不是sarcasm，即使玩梗篇幅占多数；单句玩笑不构成sarcasm。\n3否则，同时满足三条→suspected_troll：(a)核心指控是捏造事实或恶意动机断言且被表述为既定事实、无\"很可能/或许/可能\"等对冲词；(b)无可核公开锚点支撑该核心指控；(c)通篇单向贬损煽动、无任何为对方设想的平衡表述。有事实锚点、有对冲词、有平衡表述的尖锐批评/推测性评论一律real_user；情绪激烈/玩梗/夸张/标题党都不等于troll。\n4否则→real_user（含媒体资讯、机构报道、专业分析、选购经验贴、批评观点、夹带少量推广的真实内容）。差评/好评/提到品牌/机构号/文笔专业/像通稿都不构成降级理由。\nreal_user与suspected_ad最终由代码按ad_ratio复核，你把比例估准即可。\n\n【第五步：ad_evidence逐字摘录】\n从content逐字复制，不许改写/翻译/补字/拼接。最多3条每条≤60字。判ad或含推广时摘P原句（优先级：作者导流指令>模板话术>无实证单向卖点>自家平台宣传>品牌特稿证词）；判sarcasm时摘反讽原句；判troll时摘无实证指控原句；real_user且无推广无判据时给[]。不要拿R类句子凑推广证据。\n\n【证据不足怎么办，不许猜】\n摘不出任何可逐字匹配的推广原句→ad_ratio必须为0、ad_evidence为[]（sarcasm/troll判据除外），禁止凭语气/账号类型/感觉给高比例。troll与正常批评拿不准→默认real_user；sarcasm与幽默科普拿不准→默认real_user（疑罪从无）。正文截断→只判可见部分，可在reason注明\"正文截断仅据可见部分\"，不得臆测未显示内容有推广。ad_ratio>0时ad_evidence必须≥1条逐字可匹配推广原句，否则视为无效。\n\n【输出契约，严格遵守】\n只输出一个JSON对象，禁止markdown围栏、禁止任何多余文字。字段固定四个不得增删：\n{\"ad_ratio\":0.00,\"ad_evidence\":[\"原文逐字片段\"],\"authenticity\":\"real_user\",\"authenticity_reason\":\"一句话\"}\nad_ratio：0–1两位小数，不要字符串/百分号/分数。ad_evidence：字符串数组0–3个，每个≤60字且必须是content连续子串。authenticity：只能real_user/suspected_ad/suspected_troll/sarcasm之一。authenticity_reason：中文≤40字，点明主体是什么、推广占多少、有无实测/批评锚点。\n\n【校准锚例】\n例1纯通稿无实测（影石GO3S）：{\"ad_ratio\":0.90,\"ad_evidence\":[\"让记录设备真正融入日常，让每一次拍摄都充满期待\"],\"authenticity\":\"suspected_ad\",\"authenticity_reason\":\"通篇品牌卖点无实测无缺点，新品通稿\"}\n例2媒体首测含采访自制素材+跨平台boilerplate（大疆Pocket4）：{\"ad_ratio\":0.15,\"ad_evidence\":[\"【由于不支持视频，请到雷科技微信搜索查看。】\"],\"authenticity\":\"real_user\",\"authenticity_reason\":\"主体实测含采访与自制素材，仅跨平台视频提示夹带导流\"}\n例3中立对比夹自营简介（SaaS软件超市）：{\"ad_ratio\":0.10,\"ad_evidence\":[\"明点企服商城是面向中小企业的一站式SaaS软件采购平台，让选型省时又省力\"],\"authenticity\":\"real_user\",\"authenticity_reason\":\"主体四款软件中立对比，开头夹带自营平台推广\"}\n例4借答A推销B拉踩（山风侃车）：{\"ad_ratio\":0.85,\"ad_evidence\":[\"您就不用考虑小米SU7了\",\"和即将上市的小米SU7相比，空间好太多\",\"为用户提供尊贵的VIP享受\"],\"authenticity\":\"suspected_ad\",\"authenticity_reason\":\"名为答SU7实为通篇推销竞品并拉踩，推广构成主体\"}\n例5无实证榜单（字句都是你，参数编织进夸赞+购买建议，零体验）：{\"ad_ratio\":0.70,\"ad_evidence\":[\"拍照堪称行业顶级，现在四千元左右就能买到\",\"坚持五六年后可能还不卡，追求一步到位的朋友可以考虑买这款\"],\"authenticity\":\"suspected_ad\",\"authenticity_reason\":\"零体验零缺点，参数加夸赞加购买建议构成主体\"}\n例6有实测缺点的导购榜单（迈歌，规格表中性+手感指纹实测+价格批评）：{\"ad_ratio\":0.30,\"ad_evidence\":[\"推荐理由：徕卡镜头，骁龙8至尊版顶级性能，超声波指纹，全能配置，小尺寸直屏\"],\"authenticity\":\"real_user\",\"authenticity_reason\":\"规格表中性，有手感实测与价格批评，夹带无实证推荐理由\"}\n例7反讽主导卖点是靶子（观潮新消费）：{\"ad_ratio\":0.00,\"ad_evidence\":[\"科技以换色为本，是手机厂商的传统艺能\",\"改色膜厂家骂骂咧咧退出了直播。\"],\"authenticity\":\"sarcasm\",\"authenticity_reason\":\"反讽主导，明夸暗贬调侃发布会带货\"}\n例8有锚点对冲的推测性批评（Boy Sleep，非黑稿）：{\"ad_ratio\":0.00,\"ad_evidence\":[],\"authenticity\":\"real_user\",\"authenticity_reason\":\"有公开时间线锚点且用很可能对冲，属推测性批评非黑稿\"}\n边界提醒：中科院物理所式\"转述网友梗+玩梗开场+CLTC续航科普\"判real_user不判sarcasm；答主评审团式平台官方自费招募判real_user且ad_ratio=0不挂软标；盖世汽车式有归因的事件报道判real_user（品牌供图只作复核标），华尔街见闻式无归因\"全面超越其他同类产品\"通稿判suspected_ad。"

# 独立重判时的输入段占位（{title}/{author}/{is_org_account}/{author_badge_text}/{content}）。
INPUT_TAIL = "现在判读下面这条内容，只输出JSON。\ntitle：{title}\nauthor：{author}\nis_org_account：{is_org_account}\nauthor_badge_text：{author_badge_text}\ncontent：{content}"

# 并入实时分析 JSON 契约的额外字段说明。
EXTRA_FIELDS = (
    '"ad_ratio":0到1两位小数,"ad_evidence":["原文逐字片段"],'
    '"authenticity_reason":"中文≤40字"'
)


def decide(ratio: float, model_label: str) -> tuple[str, bool]:
    """按比例定档。返回 (最终档位, 是否含推广成分)。

    模型的 authenticity 只在 ratio < AD_THRESHOLD 时被采纳，且只认 sarcasm/troll
    这两个**与推广无关**的判据 —— 模型说 suspected_ad 但比例不够，一律不降级。
    """
    if ratio >= AD_THRESHOLD:
        return "suspected_ad", True
    if ratio >= SOFT_THRESHOLD:
        return (model_label if model_label in ("sarcasm", "suspected_troll") else "real_user"), True
    return (model_label if model_label in VALID_LABELS else "real_user"), False


def parse(raw: dict, content: str) -> dict:
    """校验模型输出并定档。**证据必须是原文连续子串**，对不上就标出来，不替它圆。

    返回 ok=False 时调用方必须**保留旧标签 / 标记待重试**，绝不填默认值冒充已判定。
    """
    content = content or ""
    try:
        ratio = round(float(raw.get("ad_ratio")), 2)
    except (TypeError, ValueError):
        return {"ok": False, "error": "ad_ratio 非数值"}
    if not 0.0 <= ratio <= 1.0:
        return {"ok": False, "error": f"ad_ratio 越界 {ratio}"}
    ev = [str(x) for x in (raw.get("ad_evidence") or []) if isinstance(x, str)][:3]
    if ratio > 0 and not ev:
        return {"ok": False, "error": "ratio>0 但无证据（rubric 视为无效）", "ad_ratio": ratio}
    label, soft = decide(ratio, str(raw.get("authenticity") or "real_user"))
    return {"ok": True, "ad_ratio": ratio, "ad_evidence": ev,
            "evidence_mismatch": [x for x in ev if x and x not in content],
            "model_label": raw.get("authenticity"), "final_label": label,
            "has_ad_component": soft, "reason": str(raw.get("authenticity_reason") or "")[:120]}
