#!/usr/bin/env python3
"""Controlled v132 -> v133 import/reset. Preview is required; source is untouched.

Stop all writers for preview/apply. This command creates a new database beside the
source and a recoverable backup outside the data roots. It never switches services,
replaces a runtime DB, deletes files, or invokes a model. Runtime use requires a
separately authorized operation with explicit roots, persona IDs and letters policy.
"""
import argparse
import json
from pathlib import Path
from migrations.memory_v133 import preview, apply


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    sub=parser.add_subparsers(dest='command',required=True)
    p=sub.add_parser('preview')
    for name in ('source','destination','backup'): p.add_argument('--'+name,type=Path,required=True)
    p.add_argument('--persona-id',action='append',required=True)
    p.add_argument('--letters',choices=('preserve','clear'),required=True)
    p.add_argument('--preserve',type=Path,action='append',default=[],help='additional media/workspace/config file or directory; repeatable')
    a=sub.add_parser('apply')
    a.add_argument('--plan',type=Path,required=True)
    a.add_argument('--confirm-plan',required=True)
    args=parser.parse_args()
    if args.command=='preview':
        result=preview(args.source,args.destination,args.backup,args.persona_id,args.letters,args.preserve)
        print(json.dumps({'plan':str(args.backup/'plan.json'),'plan_sha256':result['plan_sha256'],
                          'tables':{k:{a:v for a,v in d.items() if a in ('action','source_count','retained_count')} for k,d in result['tables'].items()}},ensure_ascii=False,indent=2))
    else: print(json.dumps(apply(args.plan,args.confirm_plan),ensure_ascii=False,indent=2))


if __name__=='__main__': main()
