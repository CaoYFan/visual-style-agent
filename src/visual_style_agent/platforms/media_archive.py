"""Verified originals and content-addressed checkpoints shared by collectors."""
import hashlib
from io import BytesIO
import json
import os
import re

from PIL import Image

from ..domain import AgentError
from ..storage import atomic_write, file_hash, write_json


def normalize_product_image(original):
    with Image.open(BytesIO(original)) as image:image.verify();kind=image.format
    with Image.open(BytesIO(original)) as image:
        output=BytesIO();image.convert('RGB').save(output,format='PNG');width,height=image.size
    pixels=output.getvalue()
    return pixels,kind,width,height,hashlib.sha256(pixels).hexdigest(),hashlib.sha256(original).hexdigest()


def media_checkpoint_paths(directory,source,sha=None):
    root=directory.resolve()
    cache=root/'.media-cache'
    receipt=cache/(hashlib.sha256(source.encode()).hexdigest()+'.json')
    blob=cache/'originals'/sha if sha else None
    if not receipt.resolve().is_relative_to(root) or blob and not blob.resolve().is_relative_to(root):
        raise AgentError('Product media checkpoint escaped its dataset')
    return receipt,blob


def cached_original(directory,source):
    try:
        receipt,_=media_checkpoint_paths(directory,source)
        sha=json.loads(receipt.read_bytes())['sha256']
        if not isinstance(sha,str) or not re.fullmatch('[0-9a-f]{64}',sha):return None
        _,blob=media_checkpoint_paths(directory,source,sha)
        if blob.stat().st_size>25_000_000:return None
        original=blob.read_bytes()
        if hashlib.sha256(original).hexdigest()==sha:return original
    except (OSError,ValueError,KeyError,TypeError):pass
    return None


def checkpoint_original(directory,source,original,sha,raw_path):
    receipt,blob=media_checkpoint_paths(directory,source,sha)
    if not blob.is_file() or file_hash(blob)!=sha:
        if raw_path and not blob.exists():
            blob.parent.mkdir(parents=True,exist_ok=True)
            try:os.link(raw_path,blob)
            except OSError:atomic_write(blob,original)
        else:atomic_write(blob,original)
    write_json(receipt,{'sha256':sha})
