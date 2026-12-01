# Linux 메모리 조사와 변경 원칙

이 문서는 에이전트의 `inspect_linux(memory_guidance)` 도구로 읽는 로컬 운영 지침입니다. 도구 출력과 실제 측정을 우선하며 문서 자체는 현재 시스템 상태나 변경 효과의 증거가 아닙니다.

## 측정부터 시작

- `/proc/meminfo`의 MemAvailable을 사용합니다. 사용률 하나, swap 점유율 하나로 장애를 판정하지 않습니다.
- 메모리 PSI의 some/full, vmstat의 swap-in/out·major faults·IO wait, OOM/oomd 로그를 함께 봅니다. 누적 카운터와 구간별 변화량을 구분합니다. 높은 swap 점유율은 현재 thrashing을 뜻하지 않습니다.
- 앱 RSS에는 공유 페이지가 중복될 수 있습니다. smaps_rollup의 PSS/anonymous/file 및 cgroup memory.stat·events·pressure로 원인을 좁힙니다. VM/컨테이너 메모리는 이미 호스트 지표에 포함됩니다.
- 캐시·슬랩이 회수 가능한지, 익명 메모리와 압축/디스크 swap이 병목인지 구분합니다. 정보가 없거나 권한이 없으면 추측을 실제 측정처럼 표현하지 않습니다.

## 후보 변경과 제한

- 전용 앱 cgroup의 memory.reclaim은 프로세스 종료 없이 해당 범위의 페이지 회수를 요청합니다. 보호된 대상과 다른 사용자·혼합 범위는 제외하고 16~256 MiB로 제한합니다. 회수로 swap I/O와 재접근 비용이 늘 수 있으며 성공 여부는 실제 수치로 확인합니다.
- zram은 압축된 페이지를 RAM에 저장합니다. 논리 장치 크기는 물리 RAM을 추가하지 않습니다. CPU·압축률·메타데이터 비용을 고려하고 zswap과의 중복 구성을 확인합니다. 현재 도구는 이미 구성된 `dev-zram0.swap`의 시작만 제안합니다. 장치 생성이나 패키지 설치를 실행했다고 주장하면 안 됩니다.
- zswap은 backing swap 앞의 압축 캐시입니다. 현재 도구는 상태 조회만 지원합니다.
- swappiness는 swap 사용률 목표가 아니라 익명/파일 페이지 회수의 상대 비용을 조절합니다. 0이 swap을 완전히 끄는 것은 아닙니다. 압축 swap 환경에서도 워크로드별 측정이 필요합니다.
- vfs_cache_pressure·watermark_scale_factor는 다른 메모리·IO 비용을 증가시킬 수 있습니다. 이전 값과 되돌리기 절차를 남기고 변경 후 PSI·가용 메모리·swap IO를 다시 봅니다. 설정은 현재 부팅에만 적용하며 sysctl.d에 자동 저장하지 않습니다.
- MemoryLow는 best-effort reclaim 보호이며 RAM 보장이 아닙니다. MemoryHigh는 reclaim/throttle을 유발하며 앱 지연을 증가시킬 수 있습니다. MemorySwapMax는 swap을 제한하므로 OOM 위험을 높일 수 있습니다. 사용자에게 보호된 앱의 자원 제한을 무심코 낮추지 않습니다.
- ManagedOOMPreference는 systemd-oomd 선택에만 영향을 줍니다. 커널 OOM과 별개이며 cgroup 소유자·위임 조건에 따라 무시될 수 있습니다. 설정 성공만으로 보호됐다고 판정하지 않습니다.
- renice는 CPU 스케줄링 변경이며 RAM 회수 기법이 아닙니다. 사용자 서비스 중지는 관련 작업을 중단할 수 있으므로 해당 서비스와 의존성을 확인합니다.
- `swapoff`, 전역 drop_caches, 무제한 shell, 무차별 kill을 최적화의 기본 수단으로 사용하지 않습니다. 현재 에이전트는 이러한 변경을 지원하지 않습니다.

## 승인과 검증

자동 유료 API는 기본적으로 꺼져 있습니다. 저장된 스킬과 제한된 로컬 페이지 회수 후보를 먼저 확인하며, 로컬 대응도 새 승인을 받아 실행한 뒤 검증합니다. 유료 분석을 켠 경우에도 성과 미확인 뒤에는 자동 추가 결제를 중지합니다.

조사는 자동으로 수행할 수 있지만 모든 시스템 변경은 로컬 승인 후 실행합니다. 변경 이유, 정확한 명령, 예상 효과, 이전 상태, 되돌리기 방법을 표시합니다. 되돌리기도 별도의 변경이므로 자동 수행하지 않습니다. 작업이 시간 초과됐다면 결과가 불명확한 것으로 기록하고 상태를 다시 조회합니다.

승인된 변경 결과와 새 측정을 다음 조사에 전달합니다. 조회 성공·명령 종료 코드 0·프로세스 종료 기록만으로 '최적화 스킬'을 만들지 않습니다. 인과관계를 검증하지 않은 자동 실행 규칙을 재사용하지 않습니다. 실행 후 실제 압박 해소와 연속 표본, 보호 앱 생존, OOM 지표를 검증한 대응만 스킬로 저장합니다. 다음에는 일치하는 스킬을 먼저 선택해 새 승인을 받고 실행하며 실패하면 비활성화하고 AI로 대체 조사합니다. [스킬 수명주기](SKILL_LIFECYCLE.md)의 조건을 따릅니다.

## 원문

- [Linux PSI](https://docs.kernel.org/accounting/psi.html)
- [proc 및 메모리 지표](https://docs.kernel.org/filesystems/proc.html)
- [cgroup v2 memory controller](https://docs.kernel.org/admin-guide/cgroup-v2.html)
- [vm sysctl](https://docs.kernel.org/admin-guide/sysctl/vm.html)
- [zram](https://docs.kernel.org/admin-guide/blockdev/zram.html)
- [zswap](https://docs.kernel.org/admin-guide/mm/zswap.html)
- [systemd resource control](https://www.freedesktop.org/software/systemd/man/latest/systemd.resource-control.html)
- [systemd-oomd](https://www.freedesktop.org/software/systemd/man/latest/systemd-oomd.service.html)
- [Meta TMO](https://engineering.fb.com/2022/06/20/data-infrastructure/transparent-memory-offloading-more-memory-at-a-fraction-of-the-cost-and-power/)는 압박 피드백 기반 오프로딩 설계 참고입니다. 이 프로젝트가 TMO를 구현하거나 동등한 성능을 검증한 것은 아닙니다.
