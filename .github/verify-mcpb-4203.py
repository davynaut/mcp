"""Verify the real packer on GitHub-hosted runners. This file is not part of the upstream PR."""
import errno, hashlib, json, os, platform, signal, subprocess, zipfile
from pathlib import Path

cases = {
    ('Darwin', 'x86_64'): ('macos', 'osx', 'x64', '2.0.5', '31467197d07cf429e55b5d5a533c7c597f7fb60c053f062d72c10341d910e1ec'),
    ('Darwin', 'arm64'): ('macos', 'osx', 'arm64', '2.0.5', 'b49909a925f7e4fade530098e68f5d81bf2522f083ea9b5c5534f4be60a0c348'),
    ('Linux', 'x86_64'): ('linux', 'linux', 'x64', '3.0.3', '06728273d7783660e1421c08fa0391205df92b515a225bf5733997cfb7778ca7'),
}
cross = os.environ.get('CROSS_PACK') == 'arm64'
system, rid, arch, version, expected = cases[('Darwin','arm64') if cross else (platform.system(), platform.machine())]
work = Path(os.environ['RUNNER_TEMP'])
server = 'Azure.Mcp.Server'
target = f'{system}-{arch}'
filename = f'{server}-{rid}-{arch}.mcpb'
url = f'https://github.com/microsoft/mcp/releases/download/{server}-{version}/{filename}'
original = work / filename
def sha(path):
    with path.open('rb') as f:
        return hashlib.sha256(f.read()).hexdigest()
def unpack(path, out):
    subprocess.run(['node', work / 'tools/node_modules/@anthropic-ai/mcpb/dist/cli/cli.js', 'unpack', path, out],
                   check=True, timeout=90, stdout=subprocess.DEVNULL)

print('Using published Microsoft server binaries:', url)
subprocess.run(['curl', '-fsSL', '--retry', '3', '--max-time', '150', url, '-o', original], check=True)
assert sha(original) == expected
print('Verified original SHA256', expected)
unpack(original, work / 'input')
artifacts = work / 'input/server'
launcher = artifacts / 'azmcp'
digest = sha(launcher)
print('Original launcher', oct(launcher.stat().st_mode & 0o777), digest)
# Give both packers identical executable input as in a Unix publish directory.
launcher.chmod(0o755)
info = {'servers':[{'name':server, 'version':version, 'cliName':'azmcp', 'artifactPath':server,
    'packageIcon':'servers/Azure.Mcp.Server/images/azureicon.png', 'platforms':[{
    'name':target,'operatingSystem':system,'dotnetOs':rid,'architecture':arch,
    'extension':'','native':False,'specialPurpose':False,'trimmed':True,'artifactPath':'server'}]}]}
build = work / 'build_info.json'
build.write_text(json.dumps(info))
for stage, source in [('control',work / 'upstream'), ('proposed',Path.cwd())]:
    print('Running Pack-Mcpb.ps1:', stage)
    output = work / (stage + '-packages')
    subprocess.run(['pwsh','-NoProfile','-File','eng/scripts/Pack-Mcpb.ps1','-BuildInfoPath',build,
        '-ArtifactsPath',artifacts.parent,'-OutputPath',output], cwd=source, timeout=240, check=True)
    packed = output / server / filename
    with zipfile.ZipFile(packed) as z:
        manifest = json.loads(z.read('manifest.json'))
        name = manifest['server']['entry_point']
        assert name == 'server/azmcp'
        assert manifest['server']['mcp_config']['command'] == '${__dirname}/server/azmcp'
        assert manifest['server']['mcp_config']['args'] == ['server','start']
        mode = z.getinfo(name).external_attr >> 16 & 0o777
        entries = {n.filename:(n.external_attr, n.CRC, n.file_size) for n in z.infolist() if n.filename != name}
        print(stage, 'ZIP launcher', oct(mode), 'non-launcher entries',len(entries))
        if stage == 'control':
            assert mode == 0o644
            other = entries
        else:
            assert mode == 0o755
            assert other.keys() == entries.keys()
            assert all(other[n][0] == entries[n][0] for n in entries)
            assert all(other[n] == entries[n] for n in entries if n != 'manifest.json')
            print('All non-launcher modes and all server payload CRCs match')
    out = work / (stage + ' unpacked')
    unpack(packed,out)
    exe = out / name
    assert exe.stat().st_mode & 0o777 == mode
    assert sha(exe) == digest
    print('Unpacked launcher',oct(mode),'SHA256 matches original')
    if cross:
        # Compare against the previously measured binary in the original macOS ARM64 release.
        assert digest == 'bcd8759b9050b908dd053403120957b9e0049193a5699f53ef0b564e48bb649f'
        assert os.access(exe, os.X_OK) == (stage == 'proposed')
        if stage == 'proposed':
            print('PASS macOS ARM64 packaging and extraction only; no native launch on Linux')
            with open(os.environ['GITHUB_STEP_SUMMARY'],'a') as f:
                print('**macOS ARM64 2.0.5**: verified package and extraction on Linux. 0644 → 0755. Unchanged launcher hash. No native launch in this job.',file=f)
        continue
    args = [exe, 'server', 'start']
    opts = dict(cwd=out, env={'PATH':os.environ['PATH'],'HOME':str(work),'TMPDIR':str(work),'LANG':'en_US.UTF-8'},
                stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True)
    if stage == 'control':
        try:
            proc = subprocess.Popen(args, **opts)
        except PermissionError as e:
            assert e.errno == errno.EACCES
            print('Confirmed EACCES on the unmodified upstream packer output')
        else:
            proc.kill()
            raise RuntimeError('Expected EACCES from control')
        continue
    signal.alarm(90)
    proc = subprocess.Popen(args, **opts)
    def send(message):
        proc.stdin.write(json.dumps({'jsonrpc':'2.0',**message}) + '\n')
        proc.stdin.flush()
    def call(req,method,params):
        send({'id':req,'method':method,'params':params})
        for line in proc.stdout:
            r = json.loads(line)
            if r.get('id') == req:
                assert 'result' in r, r.get('error')
                return r['result']
        raise RuntimeError('MCP server closed the connection')
    try:
        init = call(1,'initialize',{'protocolVersion':'2025-11-25','capabilities':{},
            'clientInfo':{'name':'packaging-regression','version':'1.0'}})
        print('Direct startup passed, MCP protocol',init['protocolVersion'])
        send({'method':'notifications/initialized'})
        tools = call(2,'tools/list',{})['tools']
        assert tools
        print('tools/list returned',len(tools),'tools without a post-unpack chmod')
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        signal.alarm(0)
    with open(os.environ['GITHUB_STEP_SUMMARY'],'a') as f:
        print(f'**{target} • Azure MCP {version}**: control 0644 / EACCES → proposed 0755 / {len(tools)} tools. Same launcher SHA-256 and unchanged permissions for {len(entries)} other entries.',file=f)
    print('PASS',target,version)
