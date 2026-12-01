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
    sub.add_parser('analyze');sub.add_parser('pending');sub.add_parser('skills');sub.add_parser('trace')
    p=sub.add_parser('execute');p.add_argument('id')
    args=parser.parse_args();private_directory(STATE)
    config=load(args.config)
    store=Store(STATE/'system-agent.sqlite3');tools=LinuxTools(store,config)
    if args.command=='tools':
        from system_agent.api import SCHEMAS
        result=SCHEMAS
    elif args.command=='inspect':result=tools.inspect(args.topic)
    elif args.command=='pending':result=store.pending()
    elif args.command=='skills':result=store.skills()
    elif args.command=='trace':result=store.latest_trace()
    elif args.command=='execute':result=tools.execute_approved(args.id)
    else:
        from system_agent.runner import Runner
        from system_agent.skills import Coordinator
        from system_agent.telemetry import observe
        coordinator=Coordinator(store,tools,config)
        work=coordinator.tick(observe(),force=True)
        if work:
            runner=Runner(store,tools,config,STATE)
            result=runner.run(work)
            coordinator.complete_ai(work['incident_id'],runner.last_result)
        else:result=coordinator.summary
    print(result if isinstance(result,str) else json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__':main()
