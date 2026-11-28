
import json, os, subprocess, sys, threading, time
jdir, cwd, cancel, tail_bytes = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
cmd = sys.argv[6:]  # sys.argv[5] == '--'

def put(name, text):
    tmp = os.path.join(jdir, '.' + name)
    with open(tmp, 'w') as f:
        f.write(text)
    os.replace(tmp, os.path.join(jdir, name))

def tail(log_path):
    try:
        with open(log_path, 'rb') as f:
            f.seek(max(0, os.path.getsize(log_path) - tail_bytes))
            put('tail', f.read().decode(errors='replace'))
        put('beat', repr(time.time()))
    except OSError:
        pass

os.makedirs(jdir, exist_ok=True)
put('claim', '')  # before the cancel check: see settle() in mgpu
put('beat', repr(time.time()))
log_path = os.path.join(jdir, 'log')
status = {'rc': None, 'error': None}
with open(log_path, 'wb') as log:
    if os.path.exists(cancel):
        status = {'rc': 125, 'error': 'cancelled before it started: mgpu start gave up waiting'}
        log.write((status['error'] + '\n').encode())
    else:
        try:
            p = subprocess.Popen(cmd, cwd=cwd, stdout=log, stderr=subprocess.STDOUT,
                                 start_new_session=True, env={**os.environ, 'PYTHONUNBUFFERED': '1'})
        except Exception as e:
            status = {'rc': 127, 'error': f'could not launch: {type(e).__name__}: {e}'}
            log.write((status['error'] + '\n').encode())
        else:
            put('pid', str(p.pid))
            done = threading.Event()
            def tailer():
                while not done.wait(2):
                    tail(log_path)
            t = threading.Thread(target=tailer, daemon=True)
            t.start()
            status['rc'] = p.wait()
            done.set()
            t.join()
tail(log_path)
put('status.json', json.dumps(status))
