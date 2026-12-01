"""Local GTK approval surface. Model/MCP tools cannot invoke its decision function."""
import json
import shlex
from pathlib import Path
import gi
gi.require_version('Gtk','3.0')
from gi.repository import Gtk, Gio
from system_agent.store import Store


def review(parent,state,source,config_path=None):
    store=Store(state/'system-agent.sqlite3')
    pending=store.pending()
    if not pending:
        dialog=Gtk.MessageDialog(transient_for=parent,modal=True,message_type=Gtk.MessageType.INFO,
                                buttons=Gtk.ButtonsType.CLOSE,text='승인 대기 중인 변경이 없습니다')
        dialog.run();dialog.destroy();return
    item=pending[0]; p=item['payload']
    dialog=Gtk.Dialog(title='시스템 변경 승인',transient_for=parent,modal=True)
    dialog.set_default_size(520,560)
    dialog.add_button('거부',Gtk.ResponseType.REJECT)
    dialog.add_button('승인하고 실행',Gtk.ResponseType.ACCEPT)
    text=('대상 명령\n'+shlex.join(p['argv'])+('\n표준 입력: '+p['stdin'].strip() if p.get('stdin') else '')+'\n\n권한: '+('관리자 인증 필요' if p['root'] else '현재 사용자')+
          '\n\n확인한 대상 상태\n'+json.dumps(p.get('target'),ensure_ascii=False,indent=2)+'\n\n변경 이유\n'+p['reason']+'\n\n예상 효과 (제안자의 설명)\n'+p['expected_effect']+
          '\n\n되돌리기 (자동 실행되지 않음)\n'+p['rollback']+'\n\n이 승인에는 표시된 명령 한 번만 포함됩니다.')
    view=Gtk.TextView(editable=False,cursor_visible=False,wrap_mode=Gtk.WrapMode.WORD_CHAR,
                      left_margin=16,right_margin=16,top_margin=16,bottom_margin=16)
    view.get_buffer().set_text(text)
    scroll=Gtk.ScrolledWindow();scroll.add(view)
    dialog.get_content_area().pack_start(scroll,True,True,0)
    dialog.show_all();answer=dialog.run();dialog.destroy()
    try:store.decide(item['id'],item['digest'],answer==Gtk.ResponseType.ACCEPT)
    except ValueError:
        message(parent,'승인 요청이 만료되었거나 변경됐습니다');return
    if answer!=Gtk.ResponseType.ACCEPT:return
    argv=[str(source/'.venv/bin/python'),str(source/'system_agent_cli.py'),'--config',str(config_path or source/'config.yml'),'execute',item['id']]
    try:
        proc=Gio.Subprocess.new(argv,Gio.SubprocessFlags.STDOUT_PIPE|Gio.SubprocessFlags.STDERR_PIPE)
        def done(source_proc,result):
            try:
                _,out,err=source_proc.communicate_utf8_finish(result)
                message(parent,(out or err or '실행 결과 없음')[:4000])
            except Exception as exc:message(parent,type(exc).__name__)
        proc.communicate_utf8_async(None,None,done)
    except Exception as exc:message(parent,'실행기 시작 실패: '+type(exc).__name__)


def message(parent,text):
    dialog=Gtk.MessageDialog(transient_for=parent,modal=True,message_type=Gtk.MessageType.INFO,
                            buttons=Gtk.ButtonsType.CLOSE,text=text)
    dialog.run();dialog.destroy()
