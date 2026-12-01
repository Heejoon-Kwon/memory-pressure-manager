# memory-pressure-manager

Ubuntu GNOME용 메모리 감시 및 Linux 시스템 조사 에이전트입니다. 저장된 검증 스킬로 먼저 대응하고, 스킬이 없으면 제한된 로컬 페이지 회수를 먼저 제안하고, 유료 분석을 명시적으로 허용한 경우에만 AI가 Linux 도구로 메모리 병목을 조사하고 변경을 제안하며, 사용자가 로컬 승인 창에서 확인한 명령만 실행합니다. 같은 도구를 stdio MCP 서버로도 제공합니다.

## 주요 기능

- 상단 바 RAM·API 비용 표시, 메모리 압박 알림, 앱·프로세스·Chrome 탭 조회
- 메모리/IO PSI, swap, zram/zswap, cgroup, OOM 로그, 커널 설정 조사
- 조회 시각·TTL·재부팅 식별자가 있는 SQLite 컨텍스트 캐시
- 스킬 우선 대응, 실행 후 회복 검증, 실패 스킬 비활성화와 AI 대체 조사
- OpenAI의 다단계 도구 호출, 요약 보고서와 분리된 원문 진단 이력
- 변경 명령·대상·예상 효과·되돌리기 설명을 보여주는 로컬 승인 창
- 승인 후 sysctl, 사용자 서비스, 앱 cgroup 자원 설정 등 제한된 시스템 조작
- 월간 API 예산 검사와 사용량 기록; AI 연결이 끊겨도 로컬 감시 유지

**감시 경로는 앱 종료, Chrome 탭 회수, 커널 보호 설정을 자동 실행하지 않습니다.** 보호·우선순위는 사용자 선호 정보이며 OS의 강제 종료 방지를 보장하지 않습니다. 관리자 권한이 필요한 제안은 승인 뒤 별도의 PolicyKit 인증을 거칩니다.

## 설치 및 실행

Python 3, venv, GTK 3용 PyGObject, Ubuntu GNOME 세션이 필요합니다.

```sh
git clone https://github.com/Heejoon-Kwon/memory-pressure-manager.git
cd memory-pressure-manager
./install.sh
```

설치 프로그램은 가상환경·사용자 서비스·상단 바 확장을 구성합니다. `config.yml`이 없으면 `config.example.yml`을 복사하며 기존 설정은 보존합니다. 업데이트도 저장소에서 `git pull` 후 `./install.sh`로 적용합니다.

```sh
# 관리창 직접 열기
/usr/bin/python3 window.py

# 서비스 상태 / 로그
systemctl --user status memory-pressure-manager.service
journalctl --user -u memory-pressure-manager.service -n 30
```

새 확장을 GNOME이 인식하지 못하면 다음 로그인에서 활성화됩니다. 이미 설치된 확장은 `./panel.sh`로 확인합니다.

## 설정

AI 분석을 명시적으로 사용할 때 `config.yml`에 OpenAI API 키와 월 예산을 입력합니다. 모델은 변경 가능합니다. 자동 API는 기본적으로 꺼져 있습니다. 키와 월 예산을 입력해도 자동 결제하지 않으며 로컬 감시·스킬 재사용·MCP 조회는 유지합니다.

```yaml
openai:
  automatic_analysis: false    # 원인·효과 확인 전 자동 유료 호출 차단
  max_automatic_analyses_per_day: 1
  max_automatic_model_requests: 3
  max_analysis_cost_usd: 0.02
  api_key: ""                # OpenAI secret API key 또는 OPENAI_API_KEY 환경변수
  model: gpt-6-luna
  monthly_budget_usd: 0       # 0이면 API 호출 없음; 사용할 월 예산으로 변경
system_agent:
  enabled: true              # 로컬 감시·스킬 관리; 자동 API는 별도 설정
  analysis_interval_seconds: 300
  max_tool_steps: 8
  max_tool_calls: 24
  cache_ttl_seconds:
    host: 86400
    memory: 2
    kernel_tuning: 30
```

```sh
chmod 600 config.yml
systemctl --user restart memory-pressure-manager.service
```

실제 압박이 연속 관측되면 저장된 스킬을 먼저 확인합니다. 자동 유료 분석은 별도로 명시적으로 켜야 하며, 진단으로 실행 가능한 대응이 있는지 먼저 확인하세요. 스킬 재사용에는 API를 호출하지 않고 새 승인을 요청합니다. 스킬이 없어도 보호하지 않은 전용 앱 cgroup에서 제한된 로컬 페이지 회수를 한 번 제안할 수 있으며, 이를 실행·검증해 API 없이 첫 스킬을 만들 수 있습니다. 실행 가능한 대상이 있어야 하며 회복이나 저장을 보장하지 않습니다. 실행 후 로컬 표본으로 회복을 검증하며, 처음 성공한 대응만 스킬로 저장합니다. 실패한 스킬은 비활성화합니다. 자동 분석을 켠 경우에도 이전 유료 대응이 검증에 성공하지 못하면 원인 진단 전 추가 자동 호출을 중지합니다. 동일 압박 중 반복 호출과 최근 변경 불필요 결과는 억제합니다. 사용률 경고 자체는 AI 호출 조건이 아닙니다. 호출 오류나 성과 미확인으로 중지된 자동 API는 재시작만으로 풀리지 않습니다. `doctor`로 원인을 확인한 뒤 필요할 때만 `resume-ai`로 중지 상태를 해제합니다. 로컬 비용은 추정치로 서버 결제 금액과 다를 수 있습니다.

먼저 비용 없는 로컬 진단으로 실행 버전과 학습 경로를 확인할 수 있습니다. `analyze`는 명시적인 유료 요청이므로 필요한 경우에만 실행합니다.

```sh
.venv/bin/python system_agent_cli.py --config config.yml doctor
.venv/bin/python system_agent_cli.py --config config.yml inspect memory
.venv/bin/python system_agent_cli.py --config config.yml tools
.venv/bin/python system_agent_cli.py --config config.yml analyze
```

`analyze`는 일치 스킬이 없고 조사가 필요한 경우 예산 안에서 실제 API를 호출합니다. 변경 제안이 생기면 알림이 오며 관리창의 **시스템 변경 승인**에서 확인합니다. 거부·만료된 제안은 실행되지 않습니다.

## MCP

```sh
.venv/bin/pip install -r requirements-mcp.txt
.venv/bin/python mcp_server.py --config config.yml
```

서버는 로컬 stdio 전송입니다. MCP 클라이언트가 서버 프로세스를 실행하도록 등록하며, HTTP 주소·공개 포트·OAuth 서버는 제공하지 않습니다. 클라이언트 JSON, 도구 목록과 승인 정책은 [시스템 에이전트 가이드](docs/SYSTEM_AGENT.md)를 참고하세요. 외부 MCP 클라이언트를 쓰면 이 서버 자체는 OpenAI API를 호출하지 않습니다.

## 관리창과 Chrome

앱 목록에서 보호와 숫자 우선순위(1~999, 낮을수록 중요)를 저장합니다. 기본값은 500이며 보호는 사용자가 선택합니다. 선호는 조사 에이전트에 전달되며 커널 설정을 즉시 변경하지 않습니다. 전체 호스트 메모리에 앱 RSS를 더하지 않습니다. 공유 페이지 때문에 RSS 합계가 실제 사용량보다 클 수 있습니다.

Chrome 탭을 보려면 `chrome://extensions`에서 개발자 모드를 켜고 `chrome-extension` 폴더를 압축해제된 확장으로 로드한 뒤 등록합니다.

```sh
./install-chrome-host.py <extension-id>
```

확장과 네이티브 호스트는 탭 표시·선호 저장에 사용됩니다. 현재 감시 경로는 탭 회수/종료 명령을 보내지 않습니다. 탭 제목·파비콘·주소는 OpenAI 조사에 포함하지 않습니다.

## 정책 및 한계

[메모리 관리 원칙과 커널 문서](docs/MEMORY_POLICY.md)를 도구로 읽을 수 있습니다. 에이전트는 조사와 승인 요청을 수행하며, 특정 변경이 성능을 개선하거나 OOM을 방지한다고 보장하지 않습니다. 현재 지원하는 변경은 [시스템 에이전트 가이드](docs/SYSTEM_AGENT.md)의 일곱 종류입니다. 제한된 cgroup 페이지 회수도 로컬 승인 후 실행합니다. 스킬의 저장·재사용·실패·호출 억제 기준은 [스킬 수명주기](docs/SKILL_LIFECYCLE.md)를 참고하세요. 설치되지 않은 도구나 권한이 없는 로그는 조회 불가로 반환합니다.

```sh
systemctl --user stop memory-pressure-manager.service
systemctl --user disable --now memory-pressure-manager.service
```
