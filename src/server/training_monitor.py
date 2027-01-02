"""Live training events and browser dashboard, backed by append-only JSONL."""
import json
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from importlib.resources import files
from urllib.parse import urlparse

from storage.training_runs import guide
from storage.training_runs import snapshot


# Start the training monitoring HTTP service, providing status, guidance interfaces, and built-in monitoring page resources.
def serve(run,host='127.0.0.1',port=8767):
    class Handler(BaseHTTPRequestHandler):
        # Accept only training guidance interfaces, merging JSON settings into run guidance and returning the updated result.
        def do_POST(self):
            if urlparse(self.path).path!='/api/guidance':self.send_error(404);return
            settings=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            body=json.dumps(guide(run,settings)).encode();self.send_response(200)
            self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
        # Return training event status or fixed built-in monitoring page resources; return not found for other paths.
        def do_GET(self):
            route=urlparse(self.path).path
            if route=='/api/state':body=json.dumps(snapshot(run),ensure_ascii=False).encode();mime='application/json'
            elif route in ('/', '/monitor.js', '/styles.css'):
                names = {'/': ('index.html', 'text/html'), '/monitor.js': ('monitor.js', 'text/javascript'), '/styles.css': ('styles.css', 'text/css')}
                name, mime = names[route]
                body = files('ui').joinpath('training_monitor', name).read_bytes()
            else:self.send_error(404);return
            self.send_response(200);self.send_header('Content-Type',mime+'; charset=utf-8');self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
        # Suppress default HTTP access logs to avoid duplicate terminal output from monitoring polls.
        def log_message(self,*args):pass
    ThreadingHTTPServer((host,port),Handler).serve_forever()


# Save caller guidance settings on demand, then return the current training event snapshot.
def monitor(args,directory,config=None):
    if args.get('guidance') is not None:guide(args['run'],args['guidance'])
    return snapshot(args['run'])


if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser();parser.add_argument('--run',required=True);parser.add_argument('--host',default='127.0.0.1');parser.add_argument('--port',type=int,default=8767)
    args=parser.parse_args();serve(args.run,args.host,args.port)
