"""Typed Linux inspection tools. Read commands are fixed argv; mutations are proposals only."""
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import time
import psutil


def run(argv,timeout=5,stdin=None):
    try:
        result=subprocess.run(argv,input=stdin,capture_output=True,text=True,timeout=timeout,env={**os.environ,'LC_ALL':'C'})
        return {'ok':result.returncode==0,'exit_code':result.returncode,'stdout':result.stdout[:20000], 'stderr':result.stderr[:2000]}
    except subprocess.TimeoutExpired:return {'ok':False,'error':'TimeoutExpired','outcome_unknown':True,'message':'시간 초과: 실제 시스템 상태를 다시 조회해야 합니다. 자동 재시도하지 않습니다.'}
    except (OSError,subprocess.SubprocessError) as exc:return {'ok':False,'error':type(exc).__name__}


def read(path,limit=20000):
    try:
        with Path(path).open() as file:return file.read(limit)
    except OSError as exc:return {'unavailable':type(exc).__name__}


def user_process(pid):
    proc=psutil.Process(int(pid))
    if any(uid!=os.getuid() for uid in proc.uids()):raise ValueError('other user process')
    return proc


READ_COMMANDS={
 'vmstat':['vmstat','-w','1','2'], 'swap':['swapon','--show','--bytes'],
 'block_devices':['lsblk','-J','-o','NAME,TYPE,SIZE,FSTYPE,MOUNTPOINTS'],
 'filesystem_space':['df','-hT'], 'numa':['numastat','-m'],
 'user_failed_units':['systemctl','--user','--failed','--no-pager'],
 'oom_events':['journalctl','-k','-b','--grep','[Oo]ut of memory|[Kk]illed process|oom-kill','-n','30','--no-pager'],
 'oomd_events':['journalctl','-b','-u','systemd-oomd','-n','30','--no-pager'],
 'memory_hardware':['lsmem','--json'],
}
SYSCTL_RANGES={'vm.swappiness':(0,200),'vm.vfs_cache_pressure':(0,200),'vm.watermark_scale_factor':(10,1000)}


class LinuxTools:
    def __init__(self,store,config=None):self.store=store; self.config=config or {}
    def inspect(self,topic,force=False):
        topics={
          'memory_guidance':(86400,lambda:read(Path(__file__).resolve().parents[1]/'docs/MEMORY_POLICY.md')),
          'host':(86400,lambda:{'kernel':platform.release(),'architecture':platform.machine(),'os_release':read('/etc/os-release'),'cpu_count':psutil.cpu_count(),'ram_total':psutil.virtual_memory().total}),
          'memory':(2,lambda:{'meminfo':read('/proc/meminfo'),'pressure':read('/proc/pressure/memory'),'io_pressure':read('/proc/pressure/io'),'swap':psutil.swap_memory()._asdict()}),
          'vm_counters':(2,lambda:read('/proc/vmstat')),
          'compression':(5,lambda:{'zswap_enabled':read('/sys/module/zswap/parameters/enabled'),'zram':[{'name':p.name,'size':read(p/'disksize'),'stats':read(p/'mm_stat'),'algorithm':read(p/'comp_algorithm')} for p in Path('/sys/block').glob('zram*')]}),
          'kernel_tuning':(30,lambda:{k:read('/proc/sys/'+k.replace('.','/')) for k in SYSCTL_RANGES}),
          'slab':(5,lambda:read('/proc/slabinfo')),
          'cgroup_controllers':(3600,lambda:read('/sys/fs/cgroup/cgroup.controllers')),
        }
        custom=self.config.get('system_agent',{}).get('cache_ttl_seconds',{})
        def ttl_for(default):
            ttl=float(custom.get(topic,default))
            if not 0<=ttl<=604800:raise ValueError('TTL must be 0~604800 seconds')
            return ttl
        if topic in READ_COMMANDS:return self.store.context(topic,ttl_for(10),lambda:run(READ_COMMANDS[topic]),force)
        if topic not in topics:raise ValueError('unknown topic')
        ttl,fetch=topics[topic]
        return self.store.context(topic,ttl_for(ttl),fetch,force)
    def processes(self,limit=30):
        limit=max(1,min(100,int(limit))); rows=[]
        for p in psutil.process_iter(['pid','name','memory_info','create_time','uids']):
            try:
                if p.info['uids'].real==os.getuid():rows.append({'pid':p.pid,'name':p.info['name'],'rss':p.info['memory_info'].rss,'started':p.info['create_time']})
            except (psutil.Error,TypeError):pass
        return sorted(rows,key=lambda x:-x['rss'])[:limit]
    def process_memory(self,pid):
        p=user_process(pid)
        return {'pid':p.pid,'started':p.create_time(),'memory':p.memory_info()._asdict(),'limits':read(f'/proc/{p.pid}/limits'),'smaps_rollup':read(f'/proc/{p.pid}/smaps_rollup'), 'cgroup':read(f'/proc/{p.pid}/cgroup'),'oom_score_adj':read(f'/proc/{p.pid}/oom_score_adj')}
    def cgroup(self,path):
        root=Path('/sys/fs/cgroup'); target=(root/path.lstrip('/')).resolve()
        if not target.is_relative_to(root):raise ValueError('invalid cgroup path')
        return {key:read(target/key) for key in ('memory.current','memory.stat','memory.events','memory.pressure','memory.swap.current','memory.low','memory.high','memory.max')}
    def user_unit(self,unit,force=False):
        if not isinstance(unit,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.@-]{0,119}\.(service|scope)',unit):raise ValueError('invalid user unit')
        fields=['Id','LoadState','ActiveState','SubState','InvocationID','ControlGroup','CanStop','Requires','Wants','MemoryCurrent','MemoryHigh','MemoryLow','MemorySwapMax','ManagedOOMPreference']
        argv=['systemctl','--user','show',unit,'--no-pager']
        for field in fields:argv.extend(['-p',field])
        return self.store.context('user_unit:'+unit,10,lambda:run(argv),force)
    def propose(self,action,parameters,reason,expected_effect,rollback):
        if not all(isinstance(x,str) and 5<=len(x)<=2000 for x in (reason,expected_effect,rollback)):raise ValueError('reason, expected effect and rollback are required')
        argv,root,target=self.command(action,parameters)
        payload={'action':action,'parameters':parameters,'argv':argv,'root':root,'target':target,
                 'reason':reason,'expected_effect':expected_effect,'rollback':rollback,'boot_id':self.store.boot()}
        result=self.store.propose(payload)
        run(['notify-send','메모리 관리 · 변경 승인 필요',reason[:160]])
        return result
    def unit_identity(self,unit,system=False):
        argv=['systemctl']+([] if system else ['--user'])+['show',unit,'--no-pager','-p','Id','-p','LoadState','-p','InvocationID','-p','ControlGroup']
        result=run(argv)
        if not result.get('ok'):raise ValueError('cannot inspect unit identity')
        facts=dict(line.split('=',1) for line in result['stdout'].splitlines() if '=' in line)
        if facts.get('LoadState')!='loaded' or not facts.get('Id'):raise ValueError('unit is not loaded')
        return facts
    def command(self,action,p):
        if not isinstance(p,dict):raise ValueError('parameters must be object')
        if action=='set_sysctl':
            key=p['key']; value=p['value']
            if key not in SYSCTL_RANGES or type(value)is not int or not SYSCTL_RANGES[key][0]<=value<=SYSCTL_RANGES[key][1]:raise ValueError('unsupported kernel tuning')
            return ['sysctl','-w',f'{key}={value}'],True,{'key':key,'before':read('/proc/sys/'+key.replace('.','/'))}
        if action=='renice_process':
            proc=user_process(p['pid']); nice=p['nice']
            if type(nice)is not int or not -10<=nice<=19:raise ValueError('invalid nice')
            return ['renice','-n',str(nice),'-p',str(proc.pid)],nice<proc.nice(),{'pid':proc.pid,'started':proc.create_time()}
        if action=='user_service':
            unit=p['unit']; operation=p['operation']
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.@-]{0,119}\.service',unit) or operation not in ('start','stop','restart'):raise ValueError('invalid service change')
            return ['systemctl','--user',operation,unit],False,self.unit_identity(unit)
        if action in ('set_cgroup_limit','set_oom_preference'):
            unit=p['unit']
            if not re.fullmatch(r'app-[A-Za-z0-9_.@-]{1,120}\.(scope|service)',unit):raise ValueError('only dedicated user app units')
            if action=='set_cgroup_limit':
                prop=p['property']; value=p['mib']
                if prop not in ('MemoryHigh','MemoryLow','MemorySwapMax') or type(value)is not int or not 16<=value<=psutil.virtual_memory().total//1024**2:raise ValueError('invalid cgroup limit')
                setting=f'{prop}={value}M'
            else:
                value=p['preference']
                if value not in ('none','avoid','omit'):raise ValueError('invalid OOM preference')
                setting='ManagedOOMPreference='+value
            return ['systemctl','--user','set-property','--runtime',unit,setting],False,self.unit_identity(unit)
        if action=='zram_service':
            if p.get('operation')!='start':raise ValueError('only starting compressed swap is supported')
            return ['systemctl','start','dev-zram0.swap'],True,self.unit_identity('dev-zram0.swap',system=True)
        raise ValueError('unsupported action')
    def execute_approved(self,ident):
        plan=self.store.claim(ident)
        try:
            if plan['boot_id']!=self.store.boot():raise ValueError('boot changed')
            argv,root,target=self.command(plan['action'],plan['parameters'])
            if argv!=plan['argv'] or root!=plan['root'] or target!=plan['target']:raise ValueError('target or command changed')
            binary=shutil.which(argv[0]); argv=[binary,*argv[1:]] if binary else argv
            if root:
                if not binary:raise ValueError('executable missing')
                info=Path(binary).resolve().stat()
                if info.st_uid!=0 or info.st_mode & 0o022:raise ValueError('untrusted privileged executable')
                argv=['pkexec',*argv]
            result=run(argv,timeout=60)
        except Exception as exc:result={'ok':False,'error':type(exc).__name__,'message':str(exc)[:500]}
        self.store.finish(ident,result)
        return result
