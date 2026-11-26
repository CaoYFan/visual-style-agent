"""Chinese labels for workbench and local reminders."""

REASONS = {
    'user_cancelled':'用户取消', 'user_rejected':'用户拒绝', 'learning_review':'Skill 待审核',
    'production_start':'等待开始', 'model_budget_exceeded':'模型预算不足', 'budget_exceeded':'运行预算不足',
    'model_call_overrun':'单次调用超出预留', 'model_budget_unknown':'模型用量待对账',
    'model_output_truncated':'模型输出被截断', 'model_switch':'待确认更换模型',
    'learning_incomplete':'模型未补全覆盖声明', 'learning_quality':'Skill 覆盖校验未通过',
    'stage_budget_exceeded':'阶段预算不足', 'stage_forecast_exceeded':'预计用量超出阶段额度',
    'stage_cost_deviation':'实际用量超出阶段预测', 'stage_retry_exhausted':'阶段重试额度已用完',
    'stage_retry_rate':'阶段重试比例超出限制', 'redo_limit_reached':'已达到返修次数上限',
    'stage_timeout':'阶段执行超时', 'model_error':'模型调用失败', 'pi_process_exit':'模型执行进程退出',
    'execution_error':'任务执行出错', 'resource_busy':'当前资源忙', 'image_timeout':'等待图片超时',
    'image_pending':'图片服务正在处理', 'image_failed':'图片服务执行失败', 'image_auth':'图片服务授权异常',
    'provider_disabled':'模型或图片服务未启用', 'image_set_review':'效果图待审核', 'image_batch_review':'主图已生成，等待确认是否继续',
    'image_set_rejected':'效果图被拒绝', 'effect_pending':'待生成效果图', 'confirmation':'等待人工确认',
    'quality_evidence':'质检证据无效', 'image_set_incomplete':'图组含缺少视角或未通过验证的图位',
    'needs_evidence':'采集证据不足', 'account_lease':'等待采集资源', 'needs_identity':'等待确认商品身份',
    'collection_failed':'素材采集失败，等待恢复', 'collection_checkpoint':'采集记录需重新建立',
    'target_input':'等待补充目标商品图', 'target_selection':'等待选择目标商品图',
    'album_copy_review':'等待核对识别文案',
    'production_selection':'等待选择制作模板', 'design_brief':'等待补充制作要求', 'needs_revision':'等待返修说明',
    'asset_policy':'需确认素材授权', 'authorization':'服务授权需要核对', 'uncertain_external':'外部操作结果待核实',
    'login':'商品平台需要登录', 'captcha':'商品平台需要人工验证', 'platform_restricted':'商品平台访问受限',
    'platform_budget':'等待采集额度恢复', 'platform_timeout':'商品平台响应超时',
    'platform_connection':'商品平台连接中断', 'platform_detail_missing':'商品详情缺失',
    'link_invalid':'商品链接不可用', 'product_unavailable':'商品页不可用',
    'page_not_found':'商品可能下架或页面不存在', 'not_product_page':'不是商品详情页',
    'needs_platform_update':'页面结构已变化，平台包需要更新', 'needs_references':'需补充同品牌商品',
    'unsupported_platform':'未配置支持该平台的采集器', 'page_unviewable':'看不到商品页面',
    'Submitted seed URL differs from the frozen collection':'启动失败：种子链接与冻结采集集合不一致（程序问题）',
}
CORE_PRESENTATION_ERROR='Core presentation rule has no visible evidence'


def reason_text(reason):
    if not reason:return None
    if reason.startswith(CORE_PRESENTATION_ERROR):return '构图规则缺少可见证据，校验未通过'
    return REASONS.get(reason,'其他原因')


def reason_fields(reason):
    message=reason_text(reason)
    return {'reason_text':message,'reason_detail':reason if message=='其他原因' else None}
