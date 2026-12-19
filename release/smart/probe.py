"""Run the R4 checks on a native binary or via qemu-aarch64, without external traffic."""

import json
import socket
import subprocess
import sys
import tempfile
import time


def probe(command, version):
    info = subprocess.check_output([*command, 'version'], timeout=15, text=True)
    print(info, flush=True)
    if not info.startswith(f'sing-box version {version}\n') or 'CGO: disabled' not in info:
        raise RuntimeError('wrong version or CGO setting')
    with tempfile.TemporaryDirectory(prefix='r4-', dir='/tmp') as directory, \
            socket.socket(socket.AF_UNIX) as controller:
        path = directory + '/policy.sock'
        controller.bind(path)
        controller.listen()
        controller.settimeout(15)
        config = {'outbounds': [
            {'type': 'direct', 'tag': 'a'},
            {'type': 'smart', 'tag': 'probe', 'outbounds': ['a'], 'fallback_outbound': 'a',
             'controller_addr': 'unix://' + path, 'sample_rate': 1},
        ]}
        subprocess.run([*command, 'check', '-c', 'stdin'], input=json.dumps(config).encode(),
                       check=True, timeout=15)
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            host, port = listener.getsockname()
        config['inbounds'] = [{'type': 'mixed', 'listen': host, 'listen_port': port}]
        config['route'] = {'final': 'probe'}
        with subprocess.Popen([*command, 'run', '-c', 'stdin'], stdin=subprocess.PIPE) as proc:
            try:
                proc.stdin.write(json.dumps(config).encode())
                proc.stdin.close()
                with controller.accept()[0] as client:
                    client.sendall(b'{"feature_weights":{},"context_buckets":{},"epsilon":0}\n')
                    for _ in range(2):
                        time.sleep(0.5)
                        if proc.poll() is not None:
                            raise RuntimeError('candidate exited early')
                        with socket.create_connection((host, port), timeout=1) as sock:
                            sock.sendall(b'\x05\x01\x00')
                            if sock.recv(2, socket.MSG_WAITALL) != b'\x05\x00':
                                raise RuntimeError('SOCKS5 handshake failed')
                print('PASS: stdin check, smart UDS, loopback SOCKS5 x2')
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    raise


if __name__ == '__main__':
    probe(sys.argv[2:], sys.argv[1])
