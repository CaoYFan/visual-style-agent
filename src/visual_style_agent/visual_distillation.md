## visual_measure
目标：逐张测量实际画面。
输入：图片按 image_id 排列。各图独立，依原顺序返回 frames。
字段：每帧填 image_id、layout、source_copy。purpose 按主要功能选 product_showcase 商品展示、model_display 模特展示、selling_point 卖点说明、detail 细节、spec_table 参数尺码表、color_variant 配色、care 洗护、brand_story 品牌故事、section_header 章节、promotion 促销或 other 其他。
background_kind 选 pure_white 纯白、light_solid 浅色纯色、dark_solid 深色纯色、gradient 渐变、outdoor_snow 雪景户外、outdoor_other 其他户外、indoor_scene 室内场景、graphic 平面设计底。light_kind 选 studio_soft 棚拍柔影、studio_hard 棚拍硬影、natural_bright 明亮自然光、natural_soft 柔和自然光、flat_graphic 图形无光影。说明分别放入 background_note、light_note。
crop 按原图可见边界选择。full_body 要求头顶与双脚（含鞋底）完整入画；下缘截在腿或鞋且无法精确定位关节时用 lower_edge_cut，能看清膝上或腰上裁切时用 knee_up 或 waist_up。仅服装用 garment_only，局部特写用 detail_closeup。棚拍背景在人物和标签以外核对左右留白，浅灰底用 light_solid 并记录实测颜色。subject、people 和 labels 用原图归一化坐标。product_views 仅列可见朝向，无法判定填 []。observed 记录所见，inferred 记录意图。
禁止：抄录的促销语只能进入 source_copy。标签仅记类型和版式。无法归类的图片交人工核对。
正例：白底棚拍柔影取 pure_white、studio_soft。反例：background_kind 填 White background 超出枚举。
自检：□ 图片顺序一致 □ 四个分类都在枚举内 □ 坐标与原图对应。
## visual_rules
目标：归纳设计原则。
输入：训练观察 ID、商品支持、实际品类、行业先验。
字段：principles 写规则、证据、迁移性、品牌区别、例外及先验增量。heuristics 写条件启发，categories 逐个列出实际品类锚点，misreadings 和 boundaries 说明误读与边界。
禁止：编写规则编号、未覆盖品类的推断、来源商品的检测指标或广告原文。仅输出中文可见设计特征。
正例：有两个不同商品的观察支持同一留白模式，可列原则。反例：只见一件商品便归为品牌原则，证据不足。
自检：□ 观察 ID 在输入中 □ 原则跨商品 □ 类目键与输入一致。
## visual_style_rules
目标：合成 15–25 条可迁移主规则。
输入：训练观察、支持商品、真实角色。
字段：rules 按稳定顺序输出，由程序编号；每条给主题、维度、图位、做法、适用条件和证据。lighting 维度记录光线，background 主题记录背景。光线背景分支由程序按实测汇总，省略 conditions。
禁止：按背景同义词或条件分支新增规则，引用输入以外的观察。
正例：给出主规则和训练证据，保留条件字段给程序填写。反例：为每个分支复制整条规则，产生重复。
自检：□ 条数只计主规则 □ 未填写程序生成的分支 □ 证据可查 □ 各维度至少两条。
## visual_inference
目标：为指定品类选择适用的已合成规则。
输入：仅有可选规则 ID 和摘要、待推断品类。
字段：inferred 按输入品类建键。applicable_rule_ids 选真实 ID；adjustments 给出适配；not_applicable 写不适用原因；uncertain 列明未验证项。
禁止：在说明文字中写编号，无依据时猜编号。
正例：无合适规则时返回 {"applicable_rule_ids":[],"adjustments":[],"not_applicable":"现有规则均依赖衣身轮廓","uncertain":["帽檐构图"]}。反例：选择清单外的 PR-06。
自检：□ 品类键完整 □ 所有 ID 在清单内 □ 空清单已说明原因。
## visual_author
目标：根据指定范围写简短执行说明。
输入：给定章节、图像引用与测量、已合成规则。全部执行说明用中文，只写使用者出图需要的操作。流程审批、自动修正和来源商品参数不进入执行说明。
字段：sections 只写所给章节，brand_style 为总体摘要。案例卡由 visual_cards 单独编写。
禁止：在案例文本中写位号、人数、裁切、占位词或来源文案；其他事实由程序填入。
正例：品牌概要写“主体与留白形成对照”。反例：“第 5 位全身，待补蒸馏”重复事实并含占位词。
自检：□ 引用列表一致 □ 每项少于等于 60 字 □ 无人数、裁切和占位词。
## visual_review_plan
目标：把审核原话对应到可修改对象。
输入：原话和允许的目标清单。
字段：items 每项给 target、instruction 和 quote；无法对应返回空列表，可附 explanation。
禁止：创造目标或改写原话后作为引用。
正例：关于光线规则的原话对应清单中的 rules。反例：自行增加不在清单内的 targets。
自检：□ 目标可选 □ 引用是连续原文。
## visual_cards
目标：只填指定案例卡的文字字段。
输入：references 给定参考图的引用和实测版式，fields 列出该引用此次需要的字段。
字段：cards 以给定的 reference 为键，按请求返回 intent（版式意图）、transfer（可迁移做法）、limits（限制）中的指定项，每项 1–60 字。
禁止：填写人数、裁切、位号、占位词、来源卖点和促销原文。
正例：intent 写“让轮廓与留白形成对照”。反例：“全身”“待补蒸馏”“柔软”分别混入了裁切、占位和来源文案。
自检：□ 只写请求的引用和字段 □ 无禁用词 □ 每项不超过 60 字。
## patch_style
目标：按给定问题修正已有规则。
输入：feedback_items 给出问题代码、目标 ID 与缺项；规则超限时给出合并候选。实测条件由程序负责。
字段：operations 逐项引用 feedback_id，用 modify 修改指定字段；合并时在保留 ID 中写入做法、适用条件及证据并集，删除已合并 ID。
禁止：编造图像证据、重复改写同一字段，或修改程序生成的光线背景分支。
正例：合并两条重复规则时保留两者的训练证据。反例：自行填写 conditions 中的光线、背景或主体高度。
自检：□ 每项反馈有对应操作 □ 引用来源与目标已列出 □ 证据并集完整 □ 主规则数符合要求。
