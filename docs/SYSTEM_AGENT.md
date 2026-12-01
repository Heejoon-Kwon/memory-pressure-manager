# 시스템 에이전트 운영

## 구성

- `system_agent/tools.py`: Linux 조회와 형식이 제한된 변경 제안/실행기
- `system_agent/store.py`: TTL 컨텍스트, 승인 상태, 조사 보고서, 변경 결과
- `system_agent/runner.py`: OpenAI Responses의 다단계 function calling
- `system_agent/runtime.py`: 네트워크 응답과 분리된 메모리 감시
- `system_agent/skills.py`: incident 상태, 검증된 스킬 우선 선택, 효과 검증과 AI 대체 조사
- `system_agent/spending.py`: 자동 유료 호출 기본 차단, 미검증 성과 차단기와 호출/비용 상한
- `system_agent/doctor.py`: 외부 요청 없는 실행 경로·비용·학습 경로 진단
- `system_agent/telemetry.py`: 누적 카운터와 구간별 변화를 구분하는 로컬 표본
- `approval_ui.py`: 현재 데스크톱 사용자의 승인·거부와 실행 결과 표시
- `mcp_server.py`: 동일 도구를 외부 MCP 클라이언트에 제공하는 stdio 서버

로컬 OpenAI 에이전트와 MCP는 도구 구현/상태 저장소를 공유합니다. MCP를 사용하려고 OpenAI API 키를 입력할 필요는 없습니다. MCP 클라이언트가 자체 모델로 도구를 선택합니다.

## 도구

MCP는 23개 도구를 제공합니다. 로컬 AI에는 아래 여섯 인터페이스를 전달하며, MCP에는 각 조사 주제의 `inspect_<topic>` 별칭 17개가 추가됩니다.

| 도구 | 내용 |
|---|---|
| `inspect_linux(topic, force=false)` | 아래 주제 조회, 관측 시각·만료 시각·캐시 여부·boot ID 반환 |
| `list_processes(limit=30)` | 현재 사용자의 프로세스 이름·RSS·시작 시각 |
| `inspect_process_memory(pid)` | smaps_rollup·limits·cgroup·OOM score |
| `inspect_cgroup(path)` | cgroup v2 메모리 사용/한도/압박/이벤트 |
| `inspect_user_unit(unit, force=false)` | 사용자 서비스/스코프 상태·의존성·cgroup·메모리 속성 |
| `propose_system_change(...)` | 실행하지 않고 승인 요청 생성 |

`inspect_linux` 주제:

| 주제 | 읽는 정보 | 기본 TTL (초) |
|---|---|---:|
| host | OS·커널·CPU·물리 RAM | 86400 |
| memory | meminfo·memory/IO PSI·swap | 2 |
| vm_counters | /proc/vmstat | 2 |
| compression | zram·zswap 상태 | 5 |
| kernel_tuning | 허용된 vm sysctl 값 | 30 |
| slab | /proc/slabinfo (권한에 따라 조회 불가) | 5 |
| cgroup_controllers | cgroup v2 컨트롤러 | 3600 |
| vmstat | vmstat 1초 간격 두 표본 | 10 |
| swap | swapon --show | 10 |
| block_devices | lsblk JSON | 10 |
| filesystem_space | df | 10 |
| numa | numastat -m (선택 도구) | 10 |
| user_failed_units | systemctl --user --failed | 10 |
| oom_events | 현재 부팅의 커널 OOM 로그 | 10 |
| oomd_events | systemd-oomd 로그 | 10 |
| memory_hardware | lsmem JSON | 10 |
| memory_guidance | 로컬 메모리 운영 지침과 원문 링크 | 86400 |

TTL은 `system_agent.cache_ttl_seconds.<topic>`으로 0~604800초 범위에서 설정합니다. `force=true`는 캐시를 건너뜁니다. 재부팅 시 캐시를 사용하지 않고, 승인한 변경이 완료되면 모든 컨텍스트를 무효화합니다. 프로세스 목록·프로세스 메모리·cgroup 지표는 직접 조회하며 캐시하지 않습니다. 사용자 unit 속성은 10초 캐시입니다.

## 지원하는 시스템 변경

셸 문자열을 받아 실행하는 도구는 없습니다. AI는 행동 ID와 구조화된 인자를 전달합니다.

| action | parameters | 범위 |
|---|---|---|
| reclaim_user_unit | unit, mib | 보호하지 않은 전용 앱 cgroup, 16~256 MiB memory.reclaim; 입력값까지 승인 창에 표시 |
| set_sysctl | key, value | vm.swappiness 0~200, vm.vfs_cache_pressure 0~200, vm.watermark_scale_factor 10~1000; 현재 부팅만 |
| renice_process | pid, nice | 자신의 프로세스, nice -10~19; 시작 시각 재확인 |
| user_service | unit, operation | 사용자 .service의 start/stop/restart |
| zram_service | operation: start | 이미 구성된 dev-zram0.swap 시작 |
| set_cgroup_limit | unit, property, mib | app-*.scope/service, MemoryHigh/MemoryLow/MemorySwapMax, 16 MiB~물리 RAM |
| set_oom_preference | unit, preference | 전용 app unit의 ManagedOOMPreference: none/avoid/omit |

변경 제안에는 `reason`, `expected_effect`, `rollback` 설명이 필요합니다. 이 설명은 AI의 제안이며 자동 검증된 효과나 자동 롤백이 아닙니다. unit의 실제 권한·컨트롤러 위임·설치 상태에 따라 명령이 실패할 수 있습니다. zram 패키지 설치, 장치 생성, 지속 설정 쓰기는 이 도구에 포함되지 않습니다.

제안 예:

```json
{
  "action": "set_sysctl",
  "parameters": {"key": "vm.swappiness", "value": 80},
  "reason": "현재 측정과 압축 스왑 구성을 근거로 조정 이유를 설명",
  "expected_effect": "swap IO와 PSI를 재측정해 실제 변화를 확인",
  "rollback": "관측한 변경 전 sysctl 값으로 다시 승인받아 복원"
}
```

## 승인 절차

1. 모델은 조회 도구로 근거를 수집합니다.
2. 변경 제안이 SQLite에 저장되고 데스크톱 알림이 표시됩니다.
3. 관리창의 **시스템 변경 승인**을 누르면 정확한 argv, 대상의 기존 상태, 권한, 이유, 예상 효과, 되돌리기 설명이 나타납니다.
4. 거부하면 실행하지 않습니다. 승인하면 해당 요청 한 건을 로컬 실행기가 소비합니다.
5. 관리자 권한이 필요한 경우 GUI 실행기가 `pkexec`로 인증을 요청합니다. 암호를 설정 파일이나 모델에 전달하지 않습니다.
6. 명령 직전과 이후 여러 표본을 비교하고 보호 앱 생존·OOM·실제 설정을 확인합니다. 검증된 회복만 스킬로 저장합니다. 다음 대응은 스킬부터 확인하며 세부 조건은 [스킬 수명주기](SKILL_LIFECYCLE.md)를 따릅니다.

승인 요청은 10분 뒤 만료됩니다. 해시·상태·만료·boot ID를 검사하고, 프로세스 시작 시각·unit invocation/cgroup·sysctl 이전 값의 변경을 다시 확인합니다. 한 번 실행한 승인은 재사용할 수 없습니다. MCP/모델 도구에는 승인·실행 함수가 없습니다.

사용자 서비스는 `NoNewPrivileges=yes`이며 자체적으로 권한을 높이지 않습니다. 권한 상승은 사용자의 GNOME 세션에서 연 승인 창의 실행기에서만 시도합니다. PolicyKit 실행기가 없거나 정책상 인증할 수 없으면 실패를 기록합니다. 비밀번호 없는 sudo나 전체 root 셸을 설정할 필요가 없습니다.

명령 실행 시간 초과는 결과 불명확으로 기록합니다. 일부 변경이 이미 적용됐을 수 있으므로 조회 후 판단하며 자동 재시도나 자동 롤백을 하지 않습니다. 현재 사용자 계정·로컬 코드·상태 DB는 신뢰 경계입니다. 같은 계정에서 임의 코드를 실행할 수 있는 프로그램으로부터 격리하는 보안 경계는 아닙니다.

## 로컬 MCP 클라이언트 설정

MCP 지원 의존성을 설치합니다.

```sh
.venv/bin/pip install -r requirements-mcp.txt
```

클라이언트가 stdio 서버를 실행하도록 등록합니다. `<project>`는 체크아웃의 절대 경로로 바꿉니다.

```json
{
  "mcpServers": {
    "memory-pressure-manager": {
      "command": "<project>/.venv/bin/python",
      "args": ["<project>/mcp_server.py", "--config", "<project>/config.yml"]
    }
  }
}
```

모니터/관리창과 MCP 클라이언트는 같은 사용자 계정·XDG_STATE_HOME을 사용해야 승인 요청을 공유합니다. 서버는 stdio 전용입니다. ChatGPT의 원격 MCP URL 입력란에 로컬 파일 경로를 넣어 연결할 수는 없습니다. 원격 HTTP 전송·인증·터널은 이 서버의 제공 범위가 아닙니다.

## API와 로컬 컨텍스트

자동 대응은 실제 압박의 연속 표본이 있을 때 시작하며 먼저 로컬 스킬을 찾습니다. 자동 API는 `openai.automatic_analysis: false`가 기본값입니다. 명시적으로 켜도 미검증/실패한 유료 분석 이후에는 성과 차단기가 추가 자동 호출을 막습니다. 승인된 변경 후에는 API 대신 로컬 측정으로 검증합니다. 같은 incident의 AI 재조사는 기본 최소 300초 간격의 유의한 악화 또는 대응 실패 때만 가능하고 상한도 있습니다. `max_tool_steps`는 2~20 모델 응답 라운드, `max_tool_calls`는 기본 24 조회 호출입니다. 최종 결론 응답을 따로 확보하며 각 모델 응답은 최대 1600 출력 토큰입니다. 자동 분석은 기본 1일 1회·모델 요청 3개·한 분석 예상 $0.02 상한을 추가 적용합니다. 상세 차단 조건과 비용 없는 진단은 [스킬 수명주기](SKILL_LIFECYCLE.md)를 참고하세요. API 키·월 예산이 없으면 요청하지 않습니다. 호출 전 보수적 예산 예약 후 실제 토큰 사용량을 반영합니다. 응답/사용량을 확인할 수 없으면 예약을 유지합니다. API 오류·예산 초과는 자동 재시도하지 않습니다.

다음 자료가 모델에 전달될 수 있습니다: Linux 도구 결과, 프로세스 이름·메모리 수치·cgroup, 접근 가능한 OOM 로그, 보호/우선순위 선호, 최근 조사와 변경 결과. 환경변수·설정 파일·API 키·브라우저 탭 제목/URL은 도구 결과에 포함하지 않습니다. 실제 시스템 로그에는 사용자의 앱 이름이나 경로가 있을 수 있습니다.

캐시·보고서·승인 결과는 사용자 전용 상태 폴더의 `system-agent.sqlite3`에 저장합니다. 보고서는 최신 100건 보관, 관리창에는 최신 10개 보고서와 30개 변경을 표시합니다. 최근 3개 활동의 제한된 본문을 다음 조사에 전달합니다. 검증된 메모리 대응은 구조화된 스킬로 저장합니다. 매번 새로운 승인을 받고, 실행 후 검증하며 실패 시 비활성화합니다. 사용자가 읽는 요약에는 원문 JSON을 붙이지 않습니다.
