"""Separate literal seller copy from ordinary layout descriptions and table cells."""
import re


# These describe a visual feature or the function of a section without asserting a
# seller claim. They are still source copy when explicitly prescribed as label text.
DESIGN_TERMS=set('正面 背面 侧面 黑色 白色 灰色 红色 蓝色 绿色 黄色 版型 尺码 尺码信息 尺寸 长度 厚度 肩宽 胸围 袖长 领围 袖口 领口 下摆 廓形 品牌故事 版型选择 产品结构 产品工艺 细节展示 充绒量 填充物 蓬松度 颜色选择 选颜色 选对尺码 连帽设计 领口细节 下摆细节 口袋细节 袖口细节 袖口设计 长款 中长 短款 男装 女装 童装 宽松 修身 合体 触感 季节 SIZE'.split())
COPY_PREFIX=re.compile(r'(?:[¥￥$]|标签文字|标签文案|卖点文案|印上|写上|写入文案|标价|售价|到手价|促销价|优惠价|文案(?:使用|写作|填入|为))\s*[：:=]?\s*[“「『"\']?\s*$')
NUMBER=re.compile(r'[-+]?\d+(?:[.,]\d+)*')


def policy(phrases, brands=()):
    identities={s.strip().casefold() for brand in brands for s in re.split(r'[/／|]',brand) if s.strip()}
    protected, contextual=set(),set()
    for value in phrases:
        term=value.strip()
        if not term or not any(c.isalnum() for c in term):continue
        if len(term)==1 or NUMBER.fullmatch(term) or term in DESIGN_TERMS or term.casefold() in identities:
            contextual.add(term)
        else:protected.add(term)
    return {'version':1,'protected':sorted(protected),'contextual':sorted(contextual)}


def _pattern(terms):
    # Longer matches win, with ASCII token boundaries for size codes and numbers.
    parts=[]
    for term in sorted(terms,key=lambda s:(-len(s),s)):
        before=r'(?<![A-Za-z0-9])' if term[0].isascii() and term[0].isalnum() else ''
        after=r'(?![A-Za-z0-9])' if term[-1].isascii() and term[-1].isalnum() else ''
        parts.append(before+re.escape(term)+after)
    return re.compile('|'.join(parts)) if parts else None


class CopyCheck:
    def __init__(self,definition):
        self.definition=definition
        self.protected=_pattern(definition['protected'])
        self.contextual=_pattern(definition['contextual'])

    def matches(self,text):
        found={m[0] for m in self.protected.finditer(text)} if self.protected else set()
        if self.contextual:
            found.update(m[0] for m in self.contextual.finditer(text) if COPY_PREFIX.search(text[max(0,m.start()-24):m.start()]))
        return sorted(found)

    def portable_layout(self,layout):
        # Only model-authored descriptive strings can quote the photographed copy.
        # Preserve geometry, classifications and the original paid measurement.
        result=layout.copy()
        for key in ('whitespace','background','light_quality','background_note','light_note','background_color','light_direction','observed','inferred'):
            if self.protected and key in result:result[key]=self.protected.sub('来源文字',result[key])
        return result
