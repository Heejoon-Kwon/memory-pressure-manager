"""Common tool interface for the local model and MCP. No approval/execution tool is exposed."""
import json

SCHEMAS=[
 {'name':'inspect_user_unit','description':'Read own-user systemd service/scope state, dependencies, cgroup, memory settings and OOM preference before proposing any change.','parameters':{'type':'object','properties':{'unit':{'type':'string'},'force':{'type':'boolean'}},'required':['unit']}},
 {'name':'inspect_linux','description':'Inspect a named Linux topic using TTL cache; observed_at and expires_at accompany every result. Topics: host, memory, vm_counters, compression, kernel_tuning, slab, cgroup_controllers, vmstat, swap, block_devices, filesystem_space, numa, user_failed_units, oom_events, oomd_events, memory_hardware, memory_guidance.','parameters':{'type':'object','properties':{'topic':{'type':'string'},'force':{'type':'boolean'}},'required':['topic']}},
 {'name':'list_processes','description':'List own user processes by RSS without command lines or environment.','parameters':{'type':'object','properties':{'limit':{'type':'integer'}},'required':[]}},
 {'name':'inspect_process_memory','description':'Read smaps_rollup, limits and cgroup of an own-user process.','parameters':{'type':'object','properties':{'pid':{'type':'integer'}},'required':['pid']}},
 {'name':'inspect_cgroup','description':'Inspect memory counters and limits in a cgroup under /sys/fs/cgroup.','parameters':{'type':'object','properties':{'path':{'type':'string'}},'required':['path']}},
 {'name':'propose_system_change','description':'Propose, never execute, one change: reclaim_user_unit(unit,mib), set_sysctl(key,value), renice_process(pid,nice), user_service(unit,operation), zram_service(operation=start), set_cgroup_limit(unit,property,mib), set_oom_preference(unit,preference). Requires local approval and optional interactive administrator authentication. Include expected effect and rollback. No shell or sudo password accepted.','parameters':{'type':'object','properties':{'action':{'type':'string'},'parameters':{'type':'object'},'reason':{'type':'string'},'expected_effect':{'type':'string'},'rollback':{'type':'string'}},'required':['action','parameters','reason','expected_effect','rollback']}}
]


def dispatch(tools,name,args):
    try:
        if name=='inspect_user_unit':return tools.user_unit(**args)
        if name=='inspect_linux':return tools.inspect(**args)
        if name=='list_processes':return tools.processes(**args)
        if name=='inspect_process_memory':return tools.process_memory(**args)
        if name=='inspect_cgroup':return tools.cgroup(**args)
        if name=='propose_system_change':return tools.propose(**args)
        return {'error':'unknown_tool'}
    except Exception as exc:return {'error':type(exc).__name__,'message':str(exc)[:500]}
