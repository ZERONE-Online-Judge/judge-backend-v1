#!/usr/bin/env python3
"""Build pinned offline judge toolchains; no downloads happen during judging."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
import urllib.request

ROOT=Path('/opt/zoj/toolchains')
WORK=Path('/tmp/zoj-toolchain-build')
LOCK=json.loads(Path('/tmp/toolchains.lock.json').read_text())
JOBS=str(max(1,min(8,int(os.environ.get('ZOJ_BUILD_JOBS','4')))))

def run(args,**kwargs):
    print('+', ' '.join(map(str,args)),flush=True)
    subprocess.run(list(map(str,args)),check=True,**kwargs)

def download(key):
    item=LOCK['artifacts'][key]
    dest=WORK/(key+'.archive')
    algorithm='sha256' if 'sha256' in item else 'sha512'
    for attempt in range(3):
        try:
            req=urllib.request.Request(item['url'],headers={'User-Agent':'ZOJ-pinned-toolchains/1.0'})
            with urllib.request.urlopen(req,timeout=180) as response,dest.open('wb') as output:
                shutil.copyfileobj(response,output)
            with dest.open('rb') as source:digest=hashlib.file_digest(source,algorithm).hexdigest()
            if digest!=item[algorithm]:raise ValueError('Checksum mismatch: '+key)
            return dest
        except Exception:
            dest.unlink(missing_ok=True)
            if attempt==2:raise
            time.sleep(2*(attempt+1))

def extract(key,dest,kind='tar'):
    source=download(key)
    dest.mkdir(parents=True,exist_ok=True)
    if kind=='zip':run(['unzip','-q',source,'-d',dest])
    else:run(['tar','-xf',source,'-C',dest,'--strip-components=1'])
    source.unlink()
    return dest

def python(key,version):
    dest=ROOT/('python-'+version)
    source=extract(key,WORK/key)
    env={**os.environ,'LDFLAGS':'-Wl,-rpath,'+str(dest/'lib')}
    run([source/'configure','--prefix='+str(dest),'--enable-shared','--enable-optimizations','--with-lto','--with-ensurepip=no'],cwd=source,env=env)
    run(['make','-j'+JOBS],cwd=source,env=env)
    run(['make','install'],cwd=source,env=env)
    shutil.rmtree(source)

def main():
    if os.uname().machine!='x86_64':raise RuntimeError('This locked runtime targets linux-x86_64')
    ROOT.mkdir(parents=True,exist_ok=True);WORK.mkdir(parents=True,exist_ok=True)
    binpath=ROOT/'node-v16.13.1/bin'
    resume=os.environ.get('ZOJ_TOOLCHAIN_RESUME')
    if resume not in {'pre-dotnet-20261205','post-tools-20261205'}:
        # Building the exact release avoids copying GCC 11 binaries with unknown ABI dependencies.
        source=extract('gcc11',WORK/'gcc-source');build=WORK/'gcc-build';build.mkdir()
        run([source/'configure','--prefix='+str(ROOT/'gcc-11.1.0'),'--disable-bootstrap','--disable-multilib','--disable-libsanitizer','--enable-languages=c,c++','--enable-checking=release','--with-system-zlib'],cwd=build)
        run(['make','-j'+JOBS],cwd=build);run(['make','install-strip'],cwd=build)
        shutil.rmtree(source);shutil.rmtree(build)
        python('python313','3.13.1');python('python314','3.14.10')
        extract('pypy3',ROOT/'pypy3.10-v7.3.17')
        for key,folder in [('jdk16','jdk-16.0.1'),('jdk8','jdk8'),('java17','jdk-17'),('java25','jdk-25')]:extract(key,ROOT/folder)
        for key,version in [('kotlin','1.9.10'),('kotlin24','2.4.21')]:
            target=extract(key,WORK/key,'zip')
            shutil.move(str(target/'kotlinc'),ROOT/('kotlin-'+version));shutil.rmtree(target)
        extract('node',ROOT/'node-v16.13.1')
        node_modules=ROOT/'node-v16.13.1/lib/node_modules';node_modules.mkdir(parents=True,exist_ok=True)
        extract('typescript',node_modules/'typescript')
        types=ROOT/'node-v16.13.1/lib/node_modules/@types/node'
        extract('node-types',types)
        binpath=ROOT/'node-v16.13.1/bin'
        (binpath/'tsc').symlink_to('../lib/node_modules/typescript/bin/tsc')
        extract('dotnet',ROOT/'dotnet-6.0.101')
    if resume != 'post-tools-20261205':
        feed=ROOT/'nuget-offline';feed.mkdir(exist_ok=True)
        for key in ['microsoft.netcore.app.runtime.linux-x64','microsoft.netcore.app.host.linux-x64','microsoft.aspnetcore.app.runtime.linux-x64']:
            shutil.move(str(download(key)),feed/(key+'.6.0.1.nupkg'))
        project=WORK/'dotnet-prime';project.mkdir(exist_ok=True)
        (project/'Main.csproj').write_text('<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><OutputType>Exe</OutputType><TargetFramework>net6.0</TargetFramework><AssemblyName>Main</AssemblyName><RuntimeFrameworkVersion>6.0.1</RuntimeFrameworkVersion><TargetLatestRuntimePatch>false</TargetLatestRuntimePatch><LangVersion>10.0</LangVersion></PropertyGroup></Project>')
        (project/'Program.cs').write_text('System.Console.WriteLine("ZOJ offline runtime");')
        env={**os.environ,'DOTNET_ROOT':str(ROOT/'dotnet-6.0.101'),'DOTNET_CLI_HOME':str(WORK/'dotnet-home'),'DOTNET_CLI_TELEMETRY_OPTOUT':'1','DOTNET_SKIP_FIRST_TIME_EXPERIENCE':'1','NUGET_PACKAGES':str(ROOT/'nuget-packages')}
        run([ROOT/'dotnet-6.0.101/dotnet','publish',project/'Main.csproj','--configuration','Release','--runtime','linux-x64','--self-contained','true','--source',feed,'--output',project/'out'],env=env)
        run([project/'out/Main'],env=env)
        extract('go',ROOT/'go-1.25.1')
        rust=extract('rust',WORK/'rust')
        run([rust/'install.sh','--prefix='+str(ROOT/'rust-1.90.0'),'--components=rustc,rust-std-x86_64-unknown-linux-gnu','--disable-ldconfig'])
        shutil.rmtree(rust)
    # Stable command aliases are for author tools; judge profiles use absolute paths.
    aliases={'gcc':ROOT/'gcc-11.1.0/bin/gcc','g++':ROOT/'gcc-11.1.0/bin/g++','zoj-python3.13':ROOT/'python-3.13.1/bin/python3.13','python3.14':ROOT/'python-3.14.10/bin/python3.14','pypy3':ROOT/'pypy3.10-v7.3.17/bin/pypy3','node':binpath/'node','tsc':binpath/'tsc','dotnet':ROOT/'dotnet-6.0.101/dotnet','go':ROOT/'go-1.25.1/bin/go','rustc':ROOT/'rust-1.90.0/bin/rustc','java':Path('/usr/local/lib/zoj-jdk/bin/java'),'javac':Path('/usr/local/lib/zoj-jdk/bin/javac')}
    for name,target in aliases.items():
        link=Path('/usr/local/bin')/name;link.unlink(missing_ok=True);link.symlink_to(target)
    wrapper=Path('/usr/local/bin/python3.11')
    wrapper.write_text('#!/bin/sh\nexport LD_LIBRARY_PATH="/usr/local/lib/zoj-python311/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"\nexec /usr/local/lib/zoj-python311/bin/python3.11 "$@"\n');wrapper.chmod(0o755)
    Path('/usr/local/bin/kotlinc').write_text('#!/bin/sh\nexport JAVA_HOME=/opt/zoj/toolchains/jdk8\nexec /opt/zoj/toolchains/kotlin-1.9.10/bin/kotlinc "$@"\n');Path('/usr/local/bin/kotlinc').chmod(0o755)
    shutil.rmtree(WORK)
    run(['/usr/local/bin/python3.11','-c','import sys;assert sys.version_info[:3]==(3,11,17)'])
    for key,version in [('python313','3.13.1'),('python314','3.14.10')]:run([ROOT/('python-'+version)/('bin/python'+'.'.join(version.split('.')[:2])),'-c','import sys;assert sys.version.split()[0]=="'+version+'"'])
    run([ROOT/'pypy3.10-v7.3.17/bin/pypy3','-c','import sys;assert sys.version_info[:3]==(3,10,14);assert sys.pypy_version_info[:3]==(7,3,17)'])
    checks=[(ROOT/'gcc-11.1.0/bin/gcc',['-dumpfullversion'],'11.1.0'),(Path('/usr/bin/g++'),['-dumpfullversion'],'14.2.0'),(binpath/'node',['--version'],'v16.13.1'),(binpath/'tsc',['--version'],'Version 4.2.4'),(ROOT/'dotnet-6.0.101/dotnet',['--version'],'6.0.101'),(ROOT/'go-1.25.1/bin/go',['version'],'go1.25.1'),(ROOT/'rust-1.90.0/bin/rustc',['--version'],'rustc 1.90.0')]
    for binary,args,expected in checks:
        proc=subprocess.run([binary,*args],capture_output=True,text=True,check=True)
        if expected not in proc.stdout+proc.stderr:raise RuntimeError('Unexpected tool version: '+str(binary))
    print('Pinned toolchains installed and checked',flush=True)
if __name__=='__main__':main()
