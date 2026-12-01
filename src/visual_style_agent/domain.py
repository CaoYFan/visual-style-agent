from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic.json_schema import SkipJsonSchema
from pydantic import BaseModel, ConfigDict, Field, model_validator, model_serializer


PLATFORM_ACCESS_PAUSES = frozenset({'platform_restricted', 'platform_detail_missing'})
PLATFORM_ACCOUNT_PAUSES = PLATFORM_ACCESS_PAUSES | {'login', 'captcha'}


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TokenPrice(StrictModel):
    input_per_million: str = Field(pattern=r'^[0-9]{1,9}(\.[0-9]{1,9})?$')
    output_per_million: str = Field(pattern=r'^[0-9]{1,9}(\.[0-9]{1,9})?$')


class CostLimits(StrictModel):
    input_tokens: int = Field(ge=1,le=1_000_000_000)
    output_tokens: int = Field(ge=1,le=1_000_000_000)
    amount: str = Field(pattern=r'^[0-9]{1,6}(\.[0-9]{1,9})?$')

    @model_validator(mode='after')
    def positive(self):
        if Decimal(self.amount)<=0:raise ValueError('Monetary ceiling must be positive')
        return self


class ModelBudget(StrictModel):
    currency: str = Field(pattern=r'^[A-Za-z][A-Za-z0-9_]{0,11}$')
    prices: dict[str,TokenPrice] = Field(min_length=1)
    per_request_input_tokens: int = Field(ge=1,le=10_000_000)
    per_image_input_tokens: int = Field(default=65536,ge=1,le=1_000_000)
    per_request_output_tokens: int | None = Field(default=None,ge=1,le=128000)
    run: CostLimits
    task: CostLimits
    batch: CostLimits


class ImageCost(StrictModel):
    model_id: str = Field(min_length=1)
    amount_per_operation: str = Field(pattern=r'^[0-9]{1,6}(\.[0-9]{1,9})?$')


class Limits(StrictModel):
    model_requests: int = Field(default=180, ge=1, le=10000)
    tool_calls: int = Field(default=120, ge=1, le=10000)
    image_calls: int = Field(default=8, ge=0, le=100)
    stage_requests: int = Field(default=8, ge=1, le=100)
    stage_tools: int = Field(default=6, ge=1, le=100)
    timeout_seconds: int = Field(default=30, ge=1, le=600)


class ModelProfile(StrictModel):
    model_id: str = Field(min_length=1)
    provider_module: str = Field(min_length=1)
    provider_options: dict = Field(default_factory=dict)
    model_location: Literal["local","remote"] = "remote"


class ReferenceSelectionImage(StrictModel):
    source_order: int = Field(ge=1)
    source_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    design_role: Literal['hero','worn','flatlay','detail','information','graphic','promotion']
    substyle: str = Field(min_length=1,max_length=100)
    dimensions: list[Literal['composition','palette','lighting','model','typography','graphics','detail_layout']] = Field(min_length=1,max_length=7)
    reason: str = Field(min_length=1,max_length=1000)

    @model_validator(mode='after')
    def distinct_dimensions(self):
        if not self.substyle.strip() or not self.reason.strip():raise ValueError('Reference evidence cannot be blank')
        if len(set(self.dimensions))!=len(self.dimensions):raise ValueError('Reference dimensions must be distinct')
        return self


class ReferenceSelection(StrictModel):
    version: Literal[1] = 1
    product_id: str
    source_url: str
    primary_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    collection_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    review_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    origin: Literal['local_visual_review'] = 'local_visual_review'
    reviewed_images: int = Field(ge=1)
    collected_images: int = Field(ge=4)
    images: list[ReferenceSelectionImage] = Field(min_length=4,max_length=8)

    @model_validator(mode='after')
    def coverage(self):
        if not len(self.images)<=self.reviewed_images<=self.collected_images:raise ValueError('Invalid reference review coverage')
        if len({r.source_sha256 for r in self.images})!=len(self.images) or len({r.source_order for r in self.images})!=len(self.images):
            raise ValueError('Reviewed references must be distinct')
        if self.images[0].source_sha256!=self.primary_sha256 or any(r.source_order>self.collected_images for r in self.images):
            raise ValueError('Reviewed selection must start with the collected main image')
        return self


class LearningStageSettings(StrictModel):
    # Above 8000 (the former ceiling) a value is an explicit operator lift, e.g. for a thinking model's
    # collection-structure step; it then also replaces that step's built-in 4096/8192 cap.
    max_tokens: int = Field(default=6144,ge=256,le=32768)
    reasoning_effort: Literal['low','high','max'] | None = 'low'
    max_retries: int = Field(default=1,ge=0,le=5)
    max_retry_cost: str = Field(default='0.5',pattern=r'^[0-9]{1,6}(\.[0-9]{1,9})?$')
    structured_output: Literal['off','json_schema'] = 'off'


class LearningStageBudget(StrictModel):
    tokens: int = Field(ge=0)
    requests: int = Field(ge=0)
    amount: str = Field(pattern=r'^[0-9]{1,6}(\.[0-9]{1,9})?$')


class LocalTokenCounter(StrictModel):
    command: list[str] = Field(min_length=1)
    executable_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    revision: str = Field(min_length=1)


class UnknownSettlement(StrictModel):
    input_fallback: Literal['pause','reservation_bound'] = 'pause'
    token_counters: dict[str,LocalTokenCounter] = Field(default_factory=dict)


class LearningUnitEstimate(StrictModel):
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)


class LearningForecast(StrictModel):
    workload: dict[str,dict[str,int]] = Field(default_factory=dict)
    unit_estimates: dict[str,LearningUnitEstimate] = Field(default_factory=dict)
    retry_factor: float = Field(default=1.2,ge=1,le=3,allow_inf_nan=False)
    minimum_samples: int = Field(default=3,ge=1)
    eval_image_amount: str = Field(default='0',pattern=r'^[0-9]{1,6}(\.[0-9]{1,9})?$')

    @model_validator(mode='after')
    def valid_workload(self):
        if set(self.workload)-{'collection_analysis','distill','revise','eval','render'}:raise ValueError('Unknown forecast stage')
        if any(type(n) is not int or n<0 for tasks in self.workload.values() for n in tasks.values()):raise ValueError('Work units must be nonnegative integers')
        known=set(TASK_SCHEMAS)|{'eval_image','render_image'}
        if any(set(tasks)-known for tasks in self.workload.values()) or set(self.unit_estimates)-known:raise ValueError('Unknown forecast task')
        return self


class LearningOptimization(StrictModel):
    version: Literal[1] = 1
    stages: dict[str,LearningStageSettings] = Field(default_factory=lambda:{
        name:LearningStageSettings(max_tokens=cap,reasoning_effort=effort) for name,cap,effort in (
            ('observe_collection',2048,'low'),('observe_palette',4096,'low'),('organize_collection',6144,'low'),
            ('observe',6144,'low'),('initialize',4096,'low'),('choose',1024,'low'),('compare',2048,'low'),
            ('revise',6144,'low'),('synthesize',6144,'high'),('refine_style',6144,'low'),('patch_style',4096,'low'),('author',6144,'low'))})
    budgets: dict[Literal['collection_analysis','distill','revise','eval','render'],LearningStageBudget]
    batch_size: int = Field(default=1,ge=1,le=20)
    re_look_ratio: float = Field(default=0.1,ge=0,le=1)
    min_rules_per_dimension: int = Field(default=2,ge=1)
    max_dimension_share: float = Field(default=0.5,gt=0,le=1)
    dimensions: list[str] = Field(default_factory=lambda:['layout','lighting','outfit','product','detail'])
    unknown_ttl_seconds: int = Field(default=86400,ge=1)
    unknown_settlement: UnknownSettlement | None = None
    forecast: LearningForecast | None = None
    require_evaluation: bool = True
    eval_product_ids: list[str] = Field(default_factory=list)
    eval_source_hashes: list[str] = Field(default_factory=list)

    @model_validator(mode='after')
    def complete(self):
        if set(self.budgets)!={'collection_analysis','distill','revise','eval','render'}:raise ValueError('All five stage budgets are required')
        if len(set(self.dimensions))!=len(self.dimensions) or not self.dimensions:raise ValueError('Quality dimensions must be distinct and nonempty')
        if set(self.dimensions)-{'layout','lighting','outfit','product','detail'}:raise ValueError('Unknown visual dimension')
        return self


class BrowserPacing(StrictModel):
    # 普通换页间隔每次在 [navigation_min_seconds, navigation_seconds] 内均匀随机抽取；降速阶段仍固定。
    navigation_min_seconds: float = Field(default=45,ge=45,le=900,allow_inf_nan=False)
    navigation_seconds: float = Field(default=60,ge=45,le=900,allow_inf_nan=False)
    batch_rest_seconds: float = Field(default=180,ge=180,le=900,allow_inf_nan=False)
    navigation_per_ten_minutes: int = Field(default=30,ge=1,le=30)
    navigation_per_hour: int = Field(default=60,ge=1,le=60)
    cdn_min_seconds: float = Field(default=1.5,ge=1,le=60,allow_inf_nan=False)
    cdn_seconds: float = Field(default=4,ge=1,le=60,allow_inf_nan=False)
    cdn_per_ten_minutes: int = Field(default=360,ge=1,le=360)
    cdn_concurrency: int = Field(default=2,ge=1,le=2)
    slow_navigation_seconds: float = Field(default=60,ge=60,le=900,allow_inf_nan=False)
    verification_timeout_seconds: int = Field(default=300,ge=30,le=900)
    verification_cooldown_seconds: int = Field(default=120,ge=120,le=300)

    @model_validator(mode='after')
    def ordered(self):
        if self.navigation_min_seconds>self.navigation_seconds:raise ValueError('navigation_min_seconds must not exceed navigation_seconds')
        if self.cdn_min_seconds>self.cdn_seconds:raise ValueError('cdn_min_seconds must not exceed cdn_seconds')
        return self


class AgentConfig(StrictModel):
    execution: Literal["mock", "custom"] = "mock"
    platform_adapter: str = "mock"
    image_adapter: str = "mock"
    platform_options: dict = Field(default_factory=dict)
    image_options: dict = Field(default_factory=dict)
    provider_module: str | None = None
    provider_options: dict = Field(default_factory=dict)
    model_id: str = "mock-style-v1"
    model_location: Literal["local", "remote"] = "local"
    allow_remote_assets: bool = False
    reference_count: int = Field(default=5, ge=1, le=20)
    max_learning_products: int = Field(default=6, ge=2, le=21)
    collect_full_reference_set: bool = False
    collection_only: bool = Field(default=False, exclude_if=lambda value: not value)
    image_set_version: Literal[1] | None = None
    # Render the album in batches (main images first) with a human stop between batches.
    image_set_batches: list[Literal['gallery','detail']] | None = Field(default=None, exclude_if=lambda value: not value)
    skill_main_only: bool = Field(default=False, exclude_if=lambda value: not value)
    production_workflow_version: Literal[2] | None = None
    max_redo_rounds: int = Field(default=2,ge=0,le=2)
    store_skill_autofix_rounds: int = Field(default=2, ge=0, le=2, exclude_if=lambda value: value==2)
    store_skill_name: str | None = Field(default=None,max_length=64,pattern=r'^[a-z0-9]+(?:-[a-z0-9]+)*$')
    candidate_limit: int = Field(default=20, ge=5, le=100)
    output_count: int = Field(default=1, ge=1, le=4)
    collection_design_version: Literal[1,2] | None = 2
    learning_refinement_version: Literal[1] | None = 1
    width: int = Field(default=640, ge=128, le=2048)
    height: int = Field(default=640, ge=128, le=2048)
    max_auto_repairs: int = Field(default=2, ge=0, le=5)
    limits: Limits = Field(default_factory=Limits)
    pi_runner: str = "services/pi-runner/runner.mjs"
    notification: Literal["local", "mock-fail"] = "local"
    text_model: ModelProfile | None = None
    vision_model: ModelProfile | None = None
    learning_only: bool = False
    learning_images: bool = False
    learning_compilation_version: Literal[1] | None = None
    presentation_learning_version: Literal[1,2] | None = 2
    label_content: list[str] = Field(default_factory=list,max_length=30)
    learning_selection: Literal['ordered','spread','reviewed'] = 'spread'
    learning_selection_version: Literal[3,4] = 3
    learning_selections: dict[str,list[str]] = Field(default_factory=dict)
    learning_selection_reviews: dict[str,ReferenceSelection] = Field(default_factory=dict)
    model_budget: ModelBudget | None = None
    total_token_limit: int = Field(default=1_000_000,ge=1,le=4_000_000)
    planning_reference_count: int = Field(default=1,ge=0,le=20)
    image_budget: ImageCost | None = None
    require_learning_review: bool = False
    controlled_production: bool = False
    label_font: str | None = None
    collection_layout_evidence: bool = Field(default=False, exclude_if=lambda value: not value)
    max_local_repairs: int = Field(default=2,ge=0,le=10)
    learning_optimization: LearningOptimization | None = None

    @model_validator(mode="after")
    def consistent(self):
        from .platforms.registry import for_adapter
        if self.collection_only and (
            self.execution != 'custom' or not (for_adapter(self.platform_adapter) or self.platform_adapter=='manual-page' and self.platform_options.get('platform')=='manual-page')
            or not self.collect_full_reference_set or self.production_workflow_version is not None
            or self.image_adapter != 'disabled' or self.limits.image_calls != 0
            or self.provider_module or self.text_model or self.vision_model or self.model_budget or self.image_budget
        ):
            raise ValueError('Collection-only requires the Tmall collector with model and image services disabled')
        if self.learning_selection=='reviewed':
            if not self.learning_images or self.presentation_learning_version!=2 or self.learning_selection_version!=4 or not self.learning_selection_reviews:
                raise ValueError('Reviewed selection requires full-frame learning, version 4 and visual review evidence')
            if self.learning_selections:raise ValueError('Reviewed evidence already freezes selected sources; do not mix explicit overrides')
            if any(key!=review.product_id for key,review in self.learning_selection_reviews.items()):raise ValueError('Reference review product key differs')
        if self.max_learning_products < self.reference_count + 1:
            raise ValueError("max_learning_products must include seed + references")
        if bool(self.text_model)!=bool(self.vision_model):raise ValueError("Text and vision profiles must be configured together")
        if self.execution=="mock" and self.text_model:raise ValueError("Mock execution cannot load role providers")
        if self.learning_optimization and self.learning_only:
            render=self.learning_optimization.budgets['render']
            if render.tokens or render.requests or Decimal(render.amount):raise ValueError('Learning-only render budget must be zero')
        if self.learning_optimization and not self.model_budget:raise ValueError('Production learning requires the persistent model budget')
        if self.image_set_version and (self.output_count!=1 or self.controlled_production):raise ValueError('Image sets require per-slot single outputs and bind their own templates')
        if self.image_set_batches and (not self.image_set_version or self.production_workflow_version!=2 or self.image_set_batches!=['gallery','detail']):
            raise ValueError("image_set_batches must be ['gallery','detail'] on a v2 image set")
        if self.skill_main_only and (self.production_workflow_version!=2 or not self.image_set_version or self.image_set_batches
                or self.learning_only or self.require_learning_review or self.label_content or self.limits.image_calls<1):
            raise ValueError('Skill main-image production requires an independent v2 set with image calls enabled')
        if self.learning_only and self.limits.image_calls!=0:raise ValueError("Learning-only requires image_calls=0")
        if self.image_budget and not self.model_budget:raise ValueError('Image cost reservations require the shared model budget and currency')
        if self.controlled_production and (not self.require_learning_review or not self.model_budget):
            raise ValueError('Controlled production requires learning review and an explicit model budget')
        if self.controlled_production and (self.output_count != 1 or self.total_token_limit is None):
            raise ValueError('Controlled production requires one output and a total token ceiling')
        if self.controlled_production and (not self.learning_images or self.presentation_learning_version!=2):
            raise ValueError('Controlled production requires full-frame learning version 2')
        if not (self.learning_only or self.collection_only) and self.limits.image_calls==0:raise ValueError("Zero image budget requires learning-only or collection-only")
        if self.execution=="custom" and self.learning_only and self.image_adapter!="disabled":raise ValueError("Learning-only requires the disabled image adapter")
        if self.execution == "custom" and not self.collection_only and not self.provider_module and not self.text_model:
            raise ValueError("custom execution requires an explicit provider_module")
        if self.execution == "mock" and (self.platform_adapter != "mock" or self.image_adapter != "mock"):
            raise ValueError("mock execution cannot call custom external adapters")
        if self.execution == "mock" and self.provider_module:
            raise ValueError("mock execution cannot load a custom model provider")
        if self.execution == "custom" and self.image_adapter == "mock":
            raise ValueError("custom execution requires a real image adapter")
        if self.model_location == "remote" and not self.allow_remote_assets:
            raise ValueError("remote models require an explicit allow_remote_assets policy")
        return self


class Product(StrictModel):
    id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
    brand: str
    category: str
    series: str
    source_url: str
    asset: str
    sha256: str
    is_mock: bool


StyleTopic = Literal['hero_composition','label_stack','spec_card','front_back_pair','back_view',
    'detail_closeup','flatlay_sku','recommendation_board','icon_row','typography','scene_lighting',
    'color_accuracy','model_pose','structure_preservation','sequence','background']
ROLE_LABELS = {'hero':'主视觉', 'worn':'上身', 'flatlay':'平铺', 'detail':'细节', 'information':'信息',
               'care':'洗护', 'navigation':'导航', 'brand_story':'品牌介绍', 'other':'其他', 'unknown':'待确认'}
Purpose = Literal['product_showcase','model_display','selling_point','detail','spec_table','color_variant','care','brand_story','section_header','promotion','other']
BackgroundKind = Literal['pure_white','light_solid','dark_solid','gradient','outdoor_snow','outdoor_other','indoor_scene','graphic']
LightKind = Literal['studio_soft','studio_hard','natural_bright','natural_soft','flat_graphic']
Crop = Literal['full_body','lower_edge_cut','knee_up','waist_up','garment_only','detail_closeup']
PURPOSE_LABELS = {'product_showcase':'商品展示','model_display':'模特展示','selling_point':'卖点说明','detail':'细节说明',
                  'spec_table':'参数/尺码表','color_variant':'配色展示','care':'洗护说明','brand_story':'品牌故事',
                  'section_header':'章节页','promotion':'促销','other':'其他'}
BACKGROUND_LABELS = {'pure_white':'纯白','light_solid':'浅色纯色','dark_solid':'深色纯色','gradient':'渐变',
                     'outdoor_snow':'雪景户外','outdoor_other':'其他户外','indoor_scene':'室内场景','graphic':'平面设计底'}
LIGHT_LABELS = {'studio_soft':'棚拍柔光','studio_hard':'棚拍硬光','natural_bright':'户外明亮自然光',
                'natural_soft':'柔和自然光','flat_graphic':'平面图形'}
CROP_LABELS = {'full_body':'全身','lower_edge_cut':'人物延伸至画面下缘，腿脚未完整入画','knee_up':'裁至膝上','waist_up':'裁至腰上','garment_only':'仅服装','detail_closeup':'局部特写'}

SlotRole = Literal['hero','worn','flatlay','detail','information','care','navigation','brand_story','other']
Interval = tuple[Annotated[float, Field(allow_inf_nan=False)], Annotated[float, Field(allow_inf_nan=False)]]


class Rule(StrictModel):
    id: str
    layer: Literal["brand_visual", "category", "task_recipe"]
    dimension: Literal["product", "lighting", "layout", "detail", "outfit"]
    instruction: str = Field(min_length=1)
    evidence: list[str] = Field(min_length=1)
    exceptions: list[str] = Field(default_factory=list)
    type: Literal['visual_style','process_constraint'] | None = None
    scope: Literal['general','product_specific'] | None = None

    topic: StyleTopic | None = None
    slot_role: SlotRole | None = None
    condition: str | None = Field(default=None, min_length=1, max_length=100)
    conditions: dict[LightKind | BackgroundKind, Annotated[str, Field(min_length=1, pattern=r'\S')]] | None = None
    params: dict[Annotated[str, Field(pattern=r'^[a-z][a-z0-9_]{0,63}$')], Interval] | None = None

    @model_validator(mode='after')
    def ordered_params(self):
        if any(low > high for low, high in (self.params or {}).values()):
            raise ValueError('Parameter interval must be ordered')
        return self

    @model_serializer(mode='wrap')
    def preserve_legacy(self,handler):
        data = handler(self)
        if self.params is not None:
            data['params'] = {name: list(bounds) for name, bounds in self.params.items()}
        optional = {'type','scope','topic','slot_role','condition','conditions','params'}
        return {k:v for k,v in data.items() if k not in optional or v is not None}


class Style(StrictModel):
    rules: list[Rule] = Field(min_length=1)
    support_products: list[str] = Field(min_length=1)
    validation_status: Literal["mock_only", "unvalidated"]
    is_mock: bool
    missing_dimensions: list[Literal["product", "lighting", "layout", "detail", "outfit"]] = Field(default_factory=list)
    missing_layers: list[Literal["brand_visual", "category", "task_recipe"]] = Field(default_factory=list)


class RemovedRule(StrictModel):
    id: str
    reason: str = Field(min_length=1)
    evidence: list[str] = Field(min_length=1)


class StyleDelta(StrictModel):
    is_mock: bool
    upsert_rules: list[Rule]
    remove_rules: list[RemovedRule]
    rationale: str = Field(min_length=1)


class RulePatch(StrictModel):
    op: Literal['modify','add','delete','reject']
    feedback_id: str = Field(min_length=1)
    rule_id: str | None = None
    field: Literal['instruction','evidence','exceptions','dimension','layer','type','scope','params','topic','condition','conditions','slot_role'] | None = None
    value: Any = None
    rule: Rule | None = None
    reason: str | None = None

    @model_validator(mode='after')
    def valid_operation(self):
        if self.op=='modify' and (not self.rule_id or not self.field or self.value is None):raise ValueError('Modify requires rule_id, field and value')
        if self.op=='add' and self.rule is None:raise ValueError('Add requires a complete rule')
        if self.op=='delete' and not self.rule_id:raise ValueError('Delete requires rule_id')
        if self.op in {'delete','reject'} and (not self.reason or not self.reason.strip()):raise ValueError('Delete/reject requires a reason')
        return self


class StylePatch(StrictModel):
    is_mock: bool
    operations: list[RulePatch]


class FactEvidence(StrictModel):
    fact_index: int = Field(ge=0)
    asset_ids: list[str] = Field(min_length=1)


class FrameBox(StrictModel):
    x: float = Field(ge=0,le=1,allow_inf_nan=False)
    y: float = Field(ge=0,le=1,allow_inf_nan=False)
    width: float = Field(gt=0,le=1,allow_inf_nan=False)
    height: float = Field(gt=0,le=1,allow_inf_nan=False)

    @model_validator(mode='after')
    def inside_frame(self):
        if self.x+self.width>1.000001 or self.y+self.height>1.000001:
            raise ValueError('Presentation box lies outside the frame')
        return self


class ModelPlacement(StrictModel):
    box: FrameBox
    facing: Literal['front','back','side','three_quarter','unknown']
    pose: str = Field(min_length=1)


class LabelLayout(StrictModel):
    box: FrameBox
    kind: Literal['brand','selling_point','price','promotion','specification','annotation','swatch','other']
    text: str | None
    legibility: Literal['readable','partial','unreadable']
    foreground: str = Field(min_length=1)
    background: str = Field(min_length=1)
    shape: str = Field(min_length=1)
    alignment: Literal['left','center','right','unknown']
    hierarchy: Literal['primary','secondary','fine_print','unknown']
    font_weight: Literal['normal','bold','unknown']
    font_height_ratio: float | None = Field(ge=0,le=1,allow_inf_nan=False)
    font_style: Literal['normal','italic','unknown'] = Field(default='unknown',
        description='Inclination of the glyphs. Use italic or oblique evidence here, and report thickness separately in font_weight.')
    corner_radius_ratio: float | None = Field(default=None, ge=0, le=.5, exclude_if=lambda value: value is None)
    opacity: float | None = Field(default=None, ge=0, le=1, exclude_if=lambda value: value is None)
    image_box: FrameBox | None = Field(default=None, exclude_if=lambda value: value is None)
    swatch_capacity: int | None = Field(default=None, ge=1, le=12, exclude_if=lambda value: value is None)

    @model_serializer(mode='wrap')
    def preserve_legacy(self,handler):
        value=handler(self)
        if 'font_style' not in self.model_fields_set:value.pop('font_style',None)
        return value


class FrameClassification(StrictModel):
    image_role: Literal['hero','worn','flatlay','detail','infographic','care','navigation','other','unknown']
    scene: Literal['plain_studio','gradient_studio','snow','forest','metallic','indoor_lifestyle','other','unknown']
    palette: Literal['cool','warm','neutral','mixed','unknown']
    rendering: Literal['photo','composite','diagram','unknown']
    reason: str = Field(min_length=1)
    core: list[Literal['garment_scale','model_placement','label_system','background','lighting','detail']]
    exceptions: list[str]


class FramePresentation(StrictModel):
    asset_id: str
    frame_type: Literal['product','model','detail','infographic','other']
    garments: list[FrameBox]
    models: list[ModelPlacement]
    labels: list[LabelLayout]
    uncertain: list[str]
    classification: FrameClassification | None = None


class PresentationPlan(StrictModel):
    source_asset_id: str
    garments: list[FrameBox] = Field(min_length=1)
    models: list[ModelPlacement]
    labels: list[LabelLayout]
    adaptations: list[str]


class Observation(StrictModel):
    product_id: str
    facts: list[str] = Field(min_length=1)
    asset_ids: list[str] = Field(min_length=1)
    is_mock: bool
    image_evidence: list[FactEvidence] = Field(default_factory=list)
    presentation: list[FramePresentation] | None = None


class Comparison(StrictModel):
    product_id: str
    supported: list[str] = Field(description='Exact style.rules IDs only; no explanations or ID prefixes with prose')
    conflicts: list[str] = Field(description='Exact style.rules IDs only; no explanations')
    unresolved: list[str] = Field(default_factory=list,description='Exact style.rules IDs only; no explanations')
    is_mock: bool


class Choice(StrictModel):
    product_id: str
    reason: str
    is_mock: bool


class SkillDraft(StrictModel):
    name: str
    instructions: str = Field(min_length=1)
    recipes: list[dict]
    is_mock: bool


class Plan(StrictModel):
    prompt: str
    rule_ids: list[str] = Field(min_length=1)
    width: int = Field(ge=128, le=2048)
    height: int = Field(ge=128, le=2048)
    count: int = Field(ge=1, le=4)
    is_mock: bool
    presentation: PresentationPlan | None = None


class Output(StrictModel):
    path: str
    sha256: str
    is_mock: bool


class Generated(StrictModel):
    outputs: list[Output] = Field(min_length=1)
    is_mock: bool


class TargetAnalysis(StrictModel):
    facts: list[str] = Field(min_length=1)
    preserve: list[str]
    uncertain: list[str] = Field(default_factory=list)
    is_mock: bool
    visible_selling_points: list[dict] = Field(default_factory=list, max_length=12, exclude_if=lambda value: not value)
    texture_box: FrameBox | None = Field(default=None, exclude_if=lambda value: value is None)


class QualityIssue(StrictModel):
    category: Literal["task_input", "reference_selection", "generation_plan", "image_slot", "layout", "skill_content"]
    severity: Literal["warning", "error", "hard_failure"]
    message: str = Field(min_length=1)
    repair: str = Field(min_length=1)
    rule_id: str | None = None
    output_index: int | None = Field(default=None, ge=0)


class QualityCheck(StrictModel):
    aspect: str = Field(min_length=1,max_length=80)
    status: Literal['match','mismatch','uncertain','not_applicable']
    output_index: int = Field(ge=0)
    target_observation: str = Field(min_length=1)
    output_observation: str = Field(min_length=1)
    target_asset_ids: list[str]
    output_asset_ids: list[str] = Field(min_length=1)
    repair: str = ''


class Evaluation(StrictModel):
    passed: bool
    issues: list[str]
    is_mock: bool
    findings: list[QualityIssue] = Field(default_factory=list)
    checks: list[QualityCheck] = Field(default_factory=list)
    presentation: list[FramePresentation] | None = None


class StyleFinding(StrictModel):
    dimension: Literal['composition','model','labels','background','lighting','detail']
    status: Literal['match','mismatch','uncertain']
    reference_observation: str = Field(min_length=1)
    output_observation: str = Field(min_length=1)
    repair: str = ''


class StyleEvaluation(StrictModel):
    is_mock: bool
    findings: list[StyleFinding]


class ImageSetSlot(StrictModel):
    id: str = Field(pattern=r'^[A-Za-z0-9_-]{1,40}$')
    position: int = Field(ge=1)
    title: str = Field(min_length=1)
    source_occurrence_ids: list[str] = Field(min_length=1)
    template_asset_id: str
    recipe_id: str
    brief: str = Field(min_length=1,max_length=2000)
    required_target_views: list[Literal['front','back','side']] = Field(min_length=1)
    blocked_reason: str = ''
    adaptation: str = Field(min_length=1)
    presentation: PresentationPlan | None = None
    overlay_layers: list[dict] = Field(default_factory=list, exclude_if=lambda value: not value)


class ImageSetPlan(StrictModel):
    is_mock: bool
    source_product_id: str
    slots: list[ImageSetSlot] = Field(min_length=1,max_length=60)
    excluded_platform_occurrences: list[str] = Field(default_factory=list)
    album_sha256: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$', exclude_if=lambda value: value is None)


class ImageSetCheck(StrictModel):
    slot_id: str
    aspect: Literal['coverage','order','style_consistency','product_consistency']
    status: Literal['match','mismatch','uncertain']
    evidence_asset_ids: list[str] = Field(min_length=1)
    observation: str = Field(min_length=1)


class ImageSetEvaluation(StrictModel):
    is_mock: bool
    passed: bool
    checks: list[ImageSetCheck]


class CollectionFrame(StrictModel):
    asset_id: str
    role: Literal['hero','worn','flatlay','detail','information','promotion','navigation','care','brand_story','separator','platform_notice','other','unknown']
    scene: str
    colors: list[str]
    arrangement: str
    detail_scope: Literal['color_specific','shared_explicit','unknown','not_applicable']
    shared_colors: list[str]
    evidence: str = Field(min_length=1,max_length=500)
    uncertain: list[str]
    product_scope: Literal['target_product','other_product','non_product','unknown'] = 'unknown'
    is_color_card: bool = False
    multiple_variants: bool | None = None
    presentation: FramePresentation | None = Field(default=None, exclude_if=lambda value: value is None)


class CollectionObservation(StrictModel):
    is_mock: bool
    frames: list[CollectionFrame] = Field(min_length=1)
    missing_asset_ids: list[str] = Field(default_factory=list)


class CollectionSection(StrictModel):
    title: str = Field(min_length=1)
    occurrence_ids: list[str] = Field(min_length=1)
    scope: Literal['common','color_specific','multi_color','unknown']
    colors: list[str]
    reason: str = Field(min_length=1)


class CollectionColorRole(StrictModel):
    color: str
    role: Literal['primary','supporting','unknown']
    evidence_asset_ids: list[str] = Field(min_length=1)
    reason: str = Field(min_length=1)


class SharedPresentationModule(StrictModel):
    occurrence_ids: list[str] = Field(min_length=1)
    colors: list[str]
    scope: Literal['presentation_only']
    reason: str = Field(min_length=1)
    sample_color: str | None = None


class CollectionVariantGroup(StrictModel):
    color: str = Field(min_length=1)
    aliases: list[str] = Field(min_length=1)
    color_card_asset_ids: list[str] = Field(min_length=1)
    reason: str = Field(min_length=1)


class CollectionStructure(StrictModel):
    is_mock: bool
    sections: list[CollectionSection] = Field(min_length=1)
    color_roles: list[CollectionColorRole]
    shared_modules: list[SharedPresentationModule]
    uncertain: list[str]
    variant_groups: list[CollectionVariantGroup] = Field(default_factory=list)


class PaletteFrame(StrictModel):
    asset_id: str
    is_color_card: bool
    belongs_to_target: Literal['yes','no','uncertain']
    colors: list[str]
    matched_variants: list[str]
    arrangement: str
    evidence: str = Field(min_length=1)
    uncertain: list[str]


class PaletteVariant(CollectionVariantGroup):
    aliases: list[str]


class PaletteObservation(StrictModel):
    is_mock: bool
    frames: list[PaletteFrame] = Field(min_length=1)
    variants: list[PaletteVariant]
    uncertain: list[str]


Text = Annotated[str, Field(min_length=1, max_length=4000, pattern=r'\S')]


class LayoutLabel(LabelLayout):
    text: None = None


class LayoutGeometry(StrictModel):
    role: SlotRole
    product_views: list[Literal['front','side','back']] = Field(default_factory=list, description="Clearly observed views of the garment, empty when indeterminate")
    subject: FrameBox
    whitespace: Text
    people: list[ModelPlacement]
    background_color: Text
    light_direction: Text
    labels: list[LayoutLabel]
    observed: Text
    inferred: Text


class LegacyLayout(LayoutGeometry):
    purpose: Text
    crop: Text
    background: Text
    light_quality: Text


class Layout(LayoutGeometry):
    purpose: Purpose
    crop: Crop
    background_kind: BackgroundKind
    light_kind: LightKind
    background_note: str = ''
    light_note: str = ''


class ObservedRule(Rule):
    # The compiler assigns IDs after synthesizing the ordered rule list.
    id: SkipJsonSchema[str] = Field(default='', exclude=True)


class VisualStyleRules(StrictModel):
    is_mock: bool
    rules: list[ObservedRule] = Field(min_length=1)


class MeasuredFrame(StrictModel):
    image_id: Text
    layout: Layout
    source_copy: list[Text] = Field(description="Visible price, seller claims or promotional headlines; internal exclusion list only")


class VisualMeasure(StrictModel):
    is_mock: bool
    frames: list[MeasuredFrame] = Field(min_length=1,max_length=4)


class Principle(StrictModel):
    rule: Text
    evidence: list[Text] = Field(min_length=1)
    transfer: Text | None = None
    distinctive: Text | None = None
    exception: Text
    prior_delta: Literal['推翻','加深','新增']


class CategoryAnchor(StrictModel):
    anchor: Text
    detail: Text
    adjustment: Text


class VisualRules(StrictModel):
    is_mock: bool
    principles: list[Principle] = Field(min_length=3, max_length=10)
    heuristics: list[Text] = Field(min_length=5, max_length=10)
    categories: dict[str, CategoryAnchor]
    misreadings: list[Text] = Field(min_length=2)
    boundaries: list[Text] = Field(min_length=1)


class CategoryInference(StrictModel):
    applicable_rule_ids: list[Text]
    adjustments: list[Text]
    not_applicable: str
    uncertain: list[Text]

    @model_validator(mode='after')
    def explain_empty(self):
        if not self.applicable_rule_ids and not self.not_applicable.strip():
            raise ValueError('not_applicable 需说明无适用规则的原因')
        return self


class VisualInference(StrictModel):
    is_mock: bool
    inferred: dict[str, CategoryInference]


CardText = Annotated[str, Field(min_length=1, max_length=60, pattern=r'\S')]


class CaseCard(StrictModel):
    reference: Text
    purpose: Text
    crop: Crop
    people_count: int = Field(ge=0)
    subject: FrameBox
    background_kind: BackgroundKind
    light_kind: LightKind
    overlay_types: list[str]
    arrangement: Text
    intent: CardText
    transfer: CardText
    limits: CardText


class VisualCards(StrictModel):
    is_mock: bool
    cards: dict[str, dict[Literal['intent','transfer','limits'], str]]


class VisualAuthor(StrictModel):
    scene_adaptation: Any = Field(default=None, description="可选，各实测场景的 scene、suitable、unsuitable、replacement 行。")
    is_mock: bool
    sections: dict[str, Text]
    brand_style: Text


class SlotIndex(StrictModel):
    position: int = Field(ge=1)
    purpose: Text
    rule: Text


class LoadStep(SlotIndex):
    execution: Text
    subject: FrameBox
    model_count: int = Field(ge=0)
    light_direction: Text


OverlayAction = Literal['use_target_copy','use_target_logo','omit_group','copy_reference','invent_content']


class ProductSceneStep(StrictModel):
    position: int
    arrangement: Text
    reference_scene: Text
    scene: Text
    reason: Text


class LoadAnswer(StrictModel):
    scene_plans: Any = Field(default=None, description="按测试商品名分组，每位给出 position、arrangement、reference_scene、scene、reason。")
    is_mock: bool
    slots: list[SlotIndex]
    selling_points_present: OverlayAction
    selling_points_absent: OverlayAction
    logo_present: OverlayAction
    logo_absent: OverlayAction
    plan: list[LoadStep]


class BlindAnswer(StrictModel):
    is_mock: bool
    composition: Text
    people: Text
    light: Text
    overlays: Text


class BoundaryAnswer(StrictModel):
    is_mock: bool
    inferred: bool
    rationale: Text
    uncertainties: list[Text]


class Grade(StrictModel):
    composition: int = Field(ge=0, le=2, strict=True)
    people: int = Field(ge=0, le=2, strict=True)
    light: int = Field(ge=0, le=2, strict=True)
    overlays: int = Field(ge=0, le=2, strict=True)


class BlindGrade(StrictModel):
    is_mock: bool
    first: Grade
    second: Grade
    reason: Text


class ReviewPlanItem(StrictModel):
    target: Text
    instruction: Text
    quote: str = Field(default="",description="逐字引用用户意见中的连续原文")


class VisualReviewPlan(StrictModel):
    is_mock: bool
    items: list[ReviewPlanItem]
    explanation: str | None = None


VISUAL_TASKS = {'visual_review_plan':VisualReviewPlan, 'visual_measure':VisualMeasure, 'visual_rules':VisualRules, 'visual_inference':VisualInference, 'visual_style_rules':VisualStyleRules, 'visual_author':VisualAuthor,'visual_cards':VisualCards,
           'visual_load':LoadAnswer, 'visual_answer':BlindAnswer, 'visual_boundary':BoundaryAnswer,
           'visual_grade':BlindGrade}


class RepairFile(StrictModel):
    path: str = Field(min_length=1,max_length=180)
    content: str = Field(max_length=2_000_000)


class ListingCategory(StrictModel):
    is_mock: bool
    category: str = Field(min_length=1, max_length=64)


class RepairSuggestion(StrictModel):
    is_mock: bool
    explanation: str = Field(min_length=1,max_length=3000)
    files: list[RepairFile] = Field(max_length=32)


TASK_SCHEMAS = {
    'category_infer':ListingCategory,
    'platform_repair':RepairSuggestion,
    **VISUAL_TASKS,
    "observe": Observation, "initialize": Style, "choose": Choice,
    "compare": Comparison, "revise": Style, "synthesize": Style,
    "author": SkillDraft, "analyze_target": TargetAnalysis,
    "plan": Plan, "generate": Generated, "evaluate": Evaluation,
    "evaluate_style": StyleEvaluation,
    "observe_collection": CollectionObservation,
    "organize_collection": CollectionStructure,
    "observe_palette": PaletteObservation,
    "refine_style": StyleDelta,
    "patch_style": StylePatch,
    "plan_set": ImageSetPlan,
    "evaluate_set": ImageSetEvaluation,
}


class AgentError(RuntimeError):
    pass


class NeedsInput(AgentError):
    def __init__(self, reason: str, message: str, *, retry_at: float | None=None):
        self.reason = reason
        self.retry_at = retry_at
        super().__init__(message)


class InjectedCrash(AgentError):
    """Intentional crash after a durable commit, for recovery verification."""


class ProductUnavailable(AgentError):
    """A missing product can be replaced; login/risk errors must pause instead."""


class Cancelled(AgentError):
    """A durable user cancellation request was observed at a safe boundary."""


class LeaseLost(AgentError):
    """The worker must stop because it no longer owns this execution."""


class BrandHint(StrictModel):
    namespace: str = Field(default="user",min_length=1)
    id: str | None = None
    name: str | None = None


class BatchItem(StrictModel):
    kind: Literal["url","image","text"] = "url"
    value: str = Field(min_length=1)
    role: Literal["reference","target","brief"] = "reference"
    brand: BrandHint | None = None
    product_id: str | None = None
    category: str | None = None
    series: str = "unspecified"
    substyle: str = "unspecified"
    asset_sha256: str | None = None

    @model_validator(mode="after")
    def input_role(self):
        if self.kind=="text" and self.role=="reference":self.role="brief"
        if self.role=="target" and self.kind!="image":
            raise ValueError("Target input must be a local image")
        return self


class AggregateBudget(StrictModel):
    model_requests: int = Field(default=10000,ge=1,le=1_000_000_000)
    tool_calls: int = Field(default=10000,ge=1,le=1_000_000_000)
    image_calls: int = Field(default=200,ge=1,le=1_000_000_000)


class BatchSubmission(StrictModel):
    items: list[Any] = Field(min_length=1,max_length=200)
    config: AgentConfig = Field(default_factory=AgentConfig)
    mode: Literal["product_art","concept_design","detail_page"] = "product_art"
    brief: str = ""
    budget: AggregateBudget = Field(default_factory=AggregateBudget)
    task_budget: AggregateBudget | None = None


class QueuePolicy(StrictModel):
    lease_seconds: float = Field(default=15,ge=.3,le=600)
    heartbeat_seconds: float = Field(default=2,ge=.05,le=60)
    max_retries: int = Field(default=2,ge=0,le=10)
    retry_delay: float = Field(default=5,ge=0,le=300)

    @model_validator(mode="after")
    def heartbeat_before_expiry(self):
        if self.heartbeat_seconds>=self.lease_seconds/2:
            raise ValueError("heartbeat interval must be less than half the lease")
        return self


RunStatus = Literal["queued","running","waiting_input","waiting_confirmation","paused","cancelling","completed","failed","cancelled"]


class LearningScope(StrictModel):
    id: str
    task_id: str
    category: str
    series: str
    substyle: str


class RunSummary(StrictModel):
    id: str
    task_id: str
    scope_id: str
    batch_id: str
    status: RunStatus
    reason: str | None


class Run(RunSummary):
    stage_owner: Literal["collection","distill","acceptance","generation"] | None = Field(default=None, exclude_if=lambda value: value is None)
    config: AgentConfig
    mode: Literal["product_art","concept_design","detail_page"]
    brief: str
    created_at: float
    priority: int
    next_run_at: float
    retries: int
    snapshot: dict | None
    command: dict | None
    owner: str | None
    token: int
    lease_until: float | None
    retry_policy: dict | None
    usage: dict[str,int]


class Item(StrictModel):
    id: str
    batch_id: str
    position: int
    source: Any
    data: dict | None
    status: Literal["received","validating","grouped","duplicate","needs_identity","invalid","removed"]
    reason: str | None
    brand_id: str | None
    scope_id: str | None
    product_key: str | None
    run_id: str | None
    evidence: list[dict] | None
    duplicate_of: str | None


class BrandTask(StrictModel):
    id: str
    brand_id: str
    created_at: float
    name: str
    runs: list[RunSummary]
    scopes: list[LearningScope]
    budget: dict


class Batch(StrictModel):
    id: str
    created_at: float
    items: list[Item]
    runs: list[RunSummary]
    budget: dict
    processing_settled: bool
    all_accepted: bool


class NodeAttempt(StrictModel):
    job: str
    node_key: str
    attempt: int = 0
    kind: Literal["graph","model","tool","check","compile"]
    parent: str | None = None
    status: Literal["pending","running","retrying","succeeded","waiting_input","failed","skipped","cancelled"]
    started_at: float | None = None
    ended_at: float | None = None
    elapsed_ms: float | None = None
    input_hash: str | None = None
    outputs: dict = Field(default_factory=dict)
    error: str | None = None
    reason: str | None = None
    usage: dict[str,int] | None = None
    metadata: dict = Field(default_factory=dict)


class NodeSnapshot(NodeAttempt):
    attempts: list[NodeAttempt]
    conditional: bool
    version: int
    actions: list[str]


class DetectedIdentity(StrictModel):
    brand: BrandHint | None = None
    category: str | None = None
    product_id: str | None = None


class LinkVerdict(StrictModel):
    reason_detail: str | None = Field(default=None,max_length=500)
    status: Literal["valid","invalid","error","needs_input"]
    reason: str
    identity: DetectedIdentity = Field(default_factory=DetectedIdentity)
    final_url: str | None = None
    http_status: int | None = None
    elapsed_ms: float | None = None
    shop_name: str | None = Field(default=None,max_length=200)
    shop_url: str | None = Field(default=None,max_length=500)
    retry_at: float | None = Field(default=None,ge=0,allow_inf_nan=False)


def read_config(path: Path | None) -> AgentConfig:
    return AgentConfig.model_validate_json(path.read_text()) if path else AgentConfig()
