#!/usr/bin/env python3
import argparse
import json
from pathlib import Path
from system_agent.settings import load
from system_agent.store import Store
from system_agent.tools import LinuxTools


def main():
    from probe import STATE,private_directory
    parser=argparse.ArgumentParser(); parser.add_argument('--config',default='config.yml')
    sub=parser.add_subparsers(dest='command',required=True)
    sub.add_parser('tools'); p=sub.add_parser('inspect');p.add_argument('topic')
    sub.add_parser('analyze');sub.add_parser('pending')
    p=sub.add_parser('execute');p.add_argument('id')
    args=parser.parse_args();private_directory(STATE)
    config=load(args.config)
    store=Store(STATE/'system-agent.sqlite3');tools=LinuxTools(store,config)
    if args.command=='tools':
        from system_agent.api import SCHEMAS
        result=SCHEMAS
    elif args.command=='inspect':result=tools.inspect(args.topic)
    elif args.command=='pending':result=store.pending()
    elif args.command=='execute':result=tools.execute_approved(args.id)
    else:
        from system_agent.runner import Runner
        result=Runner(store,tools,config,STATE).run({'request':'현재 시스템 메모리 병목을 조사하고 개선할 변경이 있으면 승인 요청을 만드세요.'})
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__':main()
