"""Fail-closed, local candidate generation and byte identity binding."""
import argparse
import hashlib
import json
import subprocess
import tarfile
from pathlib import Path
from datetime import datetime, timezone, timedelta

class GateError(ValueError):
    pass

def timestamp(value):
    try:
        t=datetime.fromisoformat(value.replace('Z','+00:00'))
        if t.utcoffset() != timedelta(0): raise ValueError()
        return t
    except (AttributeError, ValueError, TypeError):
        raise GateError('Missing or invalid UTC generation') from None

def value(path,key):
    try: return json.loads(path.read_text(encoding='utf-8'))[key]
    except (ValueError, OSError, KeyError, TypeError):
        raise GateError('Missing or invalid generation evidence') from None

def inventory(root):
    result={}
    for name in ('state','site','schemas'):
        folder=root/name
        if not folder.is_dir() or folder.is_symlink():
            raise GateError('Missing or unsafe candidate tree')
        for path in sorted(folder.rglob('*')):
            if path.is_symlink(): raise GateError('Unsafe symlink in candidate')
            if path.is_file():
                with path.open('rb') as stream:
                    result[path.relative_to(root).as_posix()]=hashlib.file_digest(stream,'sha256').hexdigest()
    if not result: raise GateError('Empty candidate')
    return result

def generation(root):
    gen=value(root/'state/monitor.json','last_run_at')
    timestamp(gen)
    for n in ('sources','items','events','health'):
        if value(root/f'site/api/v1/{n}.json','generated_at')!=gen:
            raise GateError('Mixed candidate generation')
    return gen

def bind(root,receipt,previous,*,now=None):
    gen=generation(root)
    t=timestamp(gen); current=now or datetime.now(timezone.utc)
    if t <= timestamp(previous) or t > current or current-t > timedelta(hours=3):
        raise GateError('Candidate generation not new and fresh')
    receipt.write_text(json.dumps({'generation':gen,'sha256':inventory(root)},sort_keys=True))
    return gen

def verify(root,receipt):
    data=json.loads(receipt.read_text())
    if data['generation']!=generation(root) or data['sha256']!=inventory(root):
        raise GateError('Candidate bytes differ from qualified receipt')
    return data['generation']

def verify_commit(root,receipt):
    gen=verify(root,receipt)
    expected=json.loads(receipt.read_text())['sha256']
    actual={}
    with subprocess.Popen(['git','-C',str(root),'archive','--format=tar','HEAD','state','site','schemas'],stdout=subprocess.PIPE) as process:
        try:
            with tarfile.open(fileobj=process.stdout,mode='r|') as archive:
                for member in archive:
                    if member.isdir(): continue
                    if not member.isfile() or member.name in actual:
                        raise GateError('Unsafe committed member')
                    stream=archive.extractfile(member)
                    digest=hashlib.sha256()
                    for chunk in iter(lambda:stream.read(1024*1024),b''):
                        digest.update(chunk)
                    actual[member.name]=digest.hexdigest()
        finally: process.stdout.close()
        if process.wait()!=0: raise GateError('Unable to verify committed tree')
    if actual!=expected: raise GateError('Committed bytes differ from qualified receipt')
    return gen

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=['previous','bind','verify','verify-commit'])
    parser.add_argument('--root',type=Path,default=Path.cwd())
    parser.add_argument('--receipt',type=Path)
    parser.add_argument('--previous-file',type=Path)
    args=parser.parse_args()
    if args.action=='previous':
        gen=generation(args.root); timestamp(gen); args.previous_file.write_text(gen)
    elif args.action=='bind':
        bind(args.root,args.receipt,args.previous_file.read_text())
    elif args.action=='verify-commit': verify_commit(args.root,args.receipt)
    else: verify(args.root,args.receipt)
    print('Candidate identity check passed')
if __name__=='__main__': main()
