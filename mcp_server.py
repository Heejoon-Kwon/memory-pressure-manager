#!/usr/bin/env python3
"""Local stdio MCP server. It exposes inspection and proposal tools, never approval."""
import argparse
from pathlib import Path
from mcp.server.fastmcp import FastMCP
from system_agent.settings import load
from system_agent.store import Store
from system_agent.tools import LinuxTools
from probe import STATE,private_directory

private_directory(STATE)
parser=argparse.ArgumentParser()
parser.add_argument('--config',default=str(Path(__file__).with_name('config.yml')))
args=parser.parse_args()
store=Store(STATE/'system-agent.sqlite3'); tools=LinuxTools(store,load(args.config))
mcp=FastMCP('memory-pressure-manager')

@mcp.tool()
def inspect_linux(topic:str,force:bool=False)->dict:
    """Inspect host, memory, compression, kernel_tuning, vmstat, swap, OOM events, storage or NUMA; returns TTL metadata."""
    return tools.inspect(topic,force)

@mcp.tool()
def list_processes(limit:int=30)->list:
    """List own process names, memory and stable start times without environment or command lines."""
    return tools.processes(limit)

@mcp.tool()
def inspect_process_memory(pid:int)->dict:
    """Inspect memory maps, cgroup and OOM score of one own process."""
    return tools.process_memory(pid)

@mcp.tool()
def inspect_cgroup(path:str)->dict:
    """Inspect cgroup memory usage, events, pressure and limits."""
    return tools.cgroup(path)

@mcp.tool()
def inspect_user_unit(unit:str,force:bool=False)->dict:
    """Read own-user unit state, dependencies, cgroup and memory settings before proposing a change."""
    return tools.user_unit(unit,force)

@mcp.tool()
def propose_system_change(action:str,parameters:dict,reason:str,expected_effect:str,rollback:str)->dict:
    """Propose reclaim_user_unit, set_sysctl, renice_process, user_service zram_service, set_cgroup_limit or set_oom_preference. Local approval is mandatory; this tool never executes."""
    return tools.propose(action,parameters,reason,expected_effect,rollback)

def topic_tool(topic):
    def inspect_topic(force:bool=False)->dict:
        return tools.inspect(topic,force)
    return inspect_topic

for topic in ('host','memory','vm_counters','compression','kernel_tuning','slab','cgroup_controllers',
              'vmstat','swap','block_devices','filesystem_space','numa','user_failed_units','oom_events','oomd_events','memory_hardware','memory_guidance'):
    mcp.tool(name='inspect_'+topic,description='Read Linux '+topic+' with observed timestamp, TTL and boot identity; no changes.')(topic_tool(topic))

if __name__=='__main__':mcp.run(transport='stdio')
