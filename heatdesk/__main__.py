"""Offline JSON command line for the workbench."""
import argparse
import json
import sqlite3
import sys

from .workbench import RuleError, State, Workbench, encode


def main():
    parser = argparse.ArgumentParser(prog='python -m heatdesk')
    parser.add_argument('--db', default='heatdesk.sqlite3')
    sub = parser.add_subparsers(dest='mode', required=True)
    for mode, actions in [('do', State.commands), ('query', State.queries)]:
        entry = sub.add_parser(mode)
        entry.add_argument('action', choices=actions)
        entry.add_argument('--at', required=True, type=int)
        entry.add_argument('--data', default='{}', help='JSON object or - for stdin')
        if mode == 'do':
            entry.add_argument('--key', required=True)
            entry.add_argument('--role', choices=State.roles, required=True)
    sub.add_parser('demo')
    args = parser.parse_args()
    desk = Workbench(args.db)
    try:
        if args.mode == 'demo':
            result = desk.demo()
        else:
            data = json.load(sys.stdin) if args.data == '-' else json.loads(args.data)
            if not isinstance(data, dict):
                raise RuleError('expected_json_object', {})
            if args.mode == 'do':
                result = desk.command(args.key, args.at, args.action, role=args.role, **data)
            else:
                result = desk.query(args.at, args.action, **data)
    except RuleError as error:
        print(encode(dict(error=error.args[0], details=error.args[1])))
        return 2
    except (ValueError, TypeError, OverflowError, sqlite3.Error) as error:
        print(encode(dict(error='command_input_or_storage_error', message=str(error))))
        return 2
    print(encode(result))
    return 0


if __name__ == '__main__':
    sys.exit(main())
