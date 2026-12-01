from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
import re
from ..domain import AgentError

NO_IMAGES='没有可用的本地主图，请把同名 _files 文件夹一起拖入，或重新保存为单个文件 MHTML。'

class SavedDOM(HTMLParser):
    def __init__(self):
        super().__init__()
        self.all_images=[];self.meta={};self.images=[];self.scripts=[];self.stack=[]
        self.fields={};self.origin=None

    def handle_comment(self,data):
        if m:=re.search(r'saved from url=\(\d+\)(https?://\S+)',data):
            self.origin=m[1].strip()

    def handle_starttag(self,tag,attrs):
        a={k:v or '' for k,v in attrs}
        ancestry=' '.join(f[1].get('class','')+' '+f[1].get('id','') for f in self.stack)
        if tag!='img' and 'style' in a and any(k in (ancestry+' '+a.get('id','')+' '+a.get('class','')) for k in ('J-detail-content','J-detail-con','detail-content')):
            for value in re.findall(r'''url\(\s*["']?([^)"']+)["']?\s*\)''',a['style']):
                self.all_images.append(({'src':value},ancestry+' '+a.get('id','')+' '+a.get('class','')))
        if tag=='meta':
            self.meta[a.get('property') or a.get('name') or a.get('itemprop')]=a.get('content','')
        elif tag=='link' and a.get('rel')=='canonical':
            self.meta['canonical']=a.get('href')
        elif tag=='img':
            owners=[f[1].get('data-product-id') for f in self.stack if f[1].get('data-product-id')]
            if owners:a['_owner']=owners[-1]
            self.all_images.append((a,ancestry))
            classes=a.get('class','').split()
            role=next((role for prefix,role in [('mainPic','main'),('thumbnailPic','gallery'),('descV8','detail')]
                       if any(c.startswith(prefix) for c in classes)),None)
            if 'richImg' in classes and any('descV8' in frame[1].get('class','') for frame in self.stack):role='detail'
            if role and 'desc_anchor' not in classes:self.images.append((role,a))
        if tag not in {'img','meta','link','br','hr','input','source','area','base','embed','param','track','wbr','col'}:
            self.stack.append((tag,a,[]))

    def handle_startendtag(self,tag,attrs):
        self.handle_starttag(tag,attrs)
        self.handle_endtag(tag)

    def handle_data(self,data):
        if not self.stack:return
        tag,a,parts=self.stack[-1]
        if tag=='script':self.scripts.append((a,data))
        elif tag!='style':
            parts.append(data)

    def handle_endtag(self,tag):
        if not any(f[0]==tag for f in self.stack):return
        while self.stack:
            name,a,parts=self.stack.pop()
            value=''.join(parts).strip()[:2000]
            cls=a.get('class','')
            ancestors=' '.join(f[1].get('id','')+' '+f[1].get('class','') for f in self.stack)
            if (any(k in cls for k in ('shopName','merchant-name','J-shop-name')) or (name=='a' and ('shop-name' in ancestors or 'crumb-wrap' in ancestors and 'name' in ancestors))) and value:
                self.fields['shop']=value
            if any(x in cls for x in ('J-campaign-name','J-special-name','special-name')) and value:self.fields.setdefault('shop',value)
            if 'J_brandName' in cls and value:self.fields['brand']=value
            if name=='li' and any(k in ancestors for k in ('parameter-brand','p-parameter','parameter2')):
                if pair:=re.match(r'^([^：:]+)[：:]\s*(.+)$',value):
                    self.fields.setdefault('properties',{})[pair[1].strip()]=pair[2].strip()
            if cls.startswith(('mainTitle','MainTitle','sku-name','pib-title-detail')) or name=='h1' and 'name' in ancestors:self.fields['title']=value
            if name=='title':self.fields['document_title']=value
            if name=='a' and re.search('旗舰店|专营店|专卖店',value):
                self.fields.update(shop=value,shop_url=a.get('href',''))
            if 'ParamsInfoItemTitle' in cls:self.fields['_key']=value
            if 'ParamsInfoItemSubTitle' in cls and self.fields.get('_key'):
                key=self.fields.pop('_key')
                if 'emphasis' in cls:key,value=value,key
                self.fields.setdefault('properties',{})[key]=value
            if self.stack and value and name not in {'script','style'}:
                self.stack[-1][2].append(value)
            if name==tag:break


def saved_document(data,name):
    images={}
    if name.lower().endswith(('.mhtml','.mht')):
        message=BytesParser(policy=policy.default).parsebytes(data)
        origin=message.get('Snapshot-Content-Location')
        html=None
        for part in message.walk():
            location=part.get('Content-Location','')
            if part.get_content_type()=='text/html' and html is None:
                html=part.get_content();origin=origin or location
            elif part.get_content_maintype()=='image':
                blob=part.get_payload(decode=True)
                if blob:
                    if location:images[location]=blob
                    if cid:=part.get('Content-ID'):images['cid:'+cid.strip('<>')]=blob
        if not html:raise AgentError('文件中没有保存的商品页面')
    else:
        origin=None
        try:html=data.decode('utf-8-sig')
        except UnicodeDecodeError:html=data.decode('gb18030',errors='replace')
    dom=SavedDOM();dom.feed(html);dom.close()
    return dom,images,origin


