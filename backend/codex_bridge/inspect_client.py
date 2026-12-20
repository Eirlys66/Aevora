"""Sandbox-side client; all authority and validation stay in the host bridge."""
import argparse
import json
import socket


def main():
    parser=argparse.ArgumentParser(description='服务器只读检查；不提供修改、重启或部署操作。')
    parser.add_argument('action',choices=('overview','storage','processes','services','logs'))
    parser.add_argument('--service')
    args=parser.parse_args()
    request={'action':args.action}
    if args.service is not None:request['service']=args.service
    try:
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as conn:
            conn.settimeout(8);conn.connect('/run/aevora-inspection.sock')
            conn.sendall((json.dumps(request)+'\n').encode())
            with conn.makefile('rb') as stream:line=stream.readline(65537)
        if len(line)>65536:raise ValueError('oversize')
        result=json.loads(line)
    except (OSError,ValueError):parser.exit(1,'服务器检查入口尚未连接；未执行任何修改。\n')
    print(json.dumps(result,ensure_ascii=False,indent=2))
    return 0 if result.get('ok') else 1


if __name__=='__main__':raise SystemExit(main())
