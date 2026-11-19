import argparse
import json
from pathlib import Path
import re
import uuid


def main():
    parser=argparse.ArgumentParser(description='Allocate a new, empty v2 verification directory.')
    parser.add_argument('--root',type=Path,default=Path(__file__).resolve().parents[1]/'verification')
    parser.add_argument('--job-id')
    args=parser.parse_args()
    ident=args.job_id or 'v2-'+uuid.uuid4().hex[:12]
    if not re.fullmatch(r'[A-Za-z0-9-]{1,64}',ident):parser.error('Invalid job id')
    if ident=='pants985419170484':parser.error('Use a new verification job id')
    root=args.root.resolve();root.mkdir(parents=True,exist_ok=True)
    directory=root/ident
    try:directory.mkdir()
    except FileExistsError:parser.error('Verification directory already exists; use a new job id')
    data=directory/'data';data.mkdir()
    print(json.dumps({'job_id':ident,'data_dir':str(data)},ensure_ascii=False))


if __name__=='__main__':main()
