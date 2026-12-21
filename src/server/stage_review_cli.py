"""Authenticated UI adapter; the server supplies workspace and session scope."""
import argparse
import json

from pipelines.reviews.service import review, set_continuation
from storage.stage_reviews import continuation_settings
from server.database_scope import command_database

parser=argparse.ArgumentParser()
parser.add_argument('--workspace',required=True)
parser.add_argument('--config')
parser.add_argument('--session',required=True)
parser.add_argument('--request',default='{}')
args=parser.parse_args()
body=json.loads(args.request)
action = body.get('action', 'status')
if action not in ('status', 'continue', 'pause', 'instruction', 'retry', 'read_continuation', 'set_continuation'):
    raise ValueError('This action is not available from the workbench')
with command_database(args.config):
    if action == 'read_continuation':
        result = continuation_settings(args.workspace, args.session)
    elif action == 'set_continuation':
        result = set_continuation(args.workspace, args.session, body.get('effective_mode'),
                                  workspace_mode=body.get('mode'))
    else:
        result = review(args.workspace, args.session, action, review_id=body.get('review_id'),
                        instruction=body.get('instruction', ''))
    print(json.dumps(result, ensure_ascii=False))
