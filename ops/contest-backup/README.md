# 대회 서버 정기 백업

운영 서버의 `zoj` 계정에서 `~/zoj-maintenance/contest-backup`을 사용한다.
이 디렉터리는 0700, 복구 키와 실행 기록은 0600으로 관리한다.
복구 키는 전용 디스크와 분리해 보관하고, 다른 관리 기기에도 별도로 보관한다.
키와 덤프를 저장소, 채팅, CI 로그에 넣지 않는다.

## 운영 방식

- 전용 300 GiB ext4 디스크를 Docker 로컬 볼륨 `zoj-contest-archive`로 연결한다.
  `zoj-contest-backup` 컨테이너가 읽기 전용으로 마운트를 유지한다.
  자동 재시작 정책은 `unless-stopped`다. 관리자 디스크 화면에서는 용량,
  여유 공간, 마지막 성공 시각을 확인할 수 있다.
- 서버의 cron이 15분 간격으로 실행한다. 작업 잠금과 서비스 배포 잠금을 함께 사용한다.
  배포 중이거나 장치 식별 정보가 맞지 않으면 이번 작업을 중단한다.
  실패는 시스템 로그의 `zoj-contest`와 디렉터리의 `cron-*.log`에서 확인한다.
- PostgreSQL 대회 DB의 일관된 논리 덤프와 전역 역할, Redis RDB를 메모리에서 생성한다.
  MinIO 자료와 패키지 작업 볼륨, 환경 설정과 Compose 파일을 읽기 전용으로
  연결하고 함께 암호화하여 Restic에 기록한다. MinIO의 임시 경로는 제외한다.
  소스는 Git의 해당 배포 커밋으로 복원한다. 각 저장소는 순차적으로 읽으므로
  변경 중인 여러 서비스에 대해 동일한 시각으로 복원하는 기능은 제공하지 않는다.
- 매일 한국 시간 03시 35분에 전체의 7분의 1씩 검사한다. 최근 1일 전체,
  시간별 72개, 일별 30개, 주별 12개, 월별 12개 및 pinned 태그를 보존한다.
  일요일에 미사용 데이터 블록을 회수하며, 04시 05분에는 최신 백업 복구를 시험한다.
  서버 자체 장애나 사이트 전체 손실에 대비한 원격 복제는 별도로 필요하다.

## 변경과 점검

아래 명령은 기존 디스크와 저장소가 준비된 경우에 사용한다.
서버에서 직접 Dockerfile을 빌드하고 파일을 갱신한 후 복구 시험을 통과해야 일정을 등록할 수 있다.
복구 키와 `expected-uuid`는 덮어쓰지 않는다. 백업과 동시에 파일을 교체하지 않는다.

```sh
cd ~/zoj-maintenance/contest-backup
docker build -t zoj-contest-archive:1 .
python3 backup.py status
python3 backup.py backup
python3 backup.py drill
bash schedule.sh
```

빌드 컨텍스트는 .dockerignore로 Dockerfile에 한정한다.
백업용 컨테이너는 호스트 네트워크와 Docker 소켓을 사용하지 않는다.
복구 시험은 모든 팩을 읽어 무결성을 확인하고 별도의 PostgreSQL 컨테이너에
실제로 복원한다. Redis 검사 후 DB에 등록된 문제 첨부 파일과 테스트 입출력 키를
백업한 MinIO 메타데이터와 대조한다. 최근 결과는 `last-success`, `last-check`,
`last-drill`에서 확인한다.

## 장애 복구

복구할 때는 기존 볼륨을 보존하고 모든 쓰기 작업을 중지한다. 복구용 기기에서
디스크의 장치와 UUID를 대조한 후 기존 파일시스템을 읽기 전용으로 마운트한다.
`RESTIC_REPOSITORY`는 디스크의 restic 디렉터리로, `RESTIC_PASSWORD_FILE`은
보관한 복구 키의 경로로 설정한다. `restic --no-lock snapshots`에서 복구 지점을
고른 뒤 별도의 비어 있는 비공개 경로에 복원한다.

```sh
restic --no-lock restore "$SNAPSHOT" --verify --target "$NEW_EMPTY_PATH"
```

격리된 환경에 필요한 DB 역할을 먼저 확인하고 새 대회 DB에
`database/contest.dump`를 pg_restore로 복원한다. Redis는 `database/cache.rdb`,
MinIO는 `deploy_minio_data` 하위 전체, 패키지는 `deploy_package_operations`,
설정은 `config`를 사용한다. 서비스 시작 전 재실행 위험이 있는 큐를 확인하고
파일 참조, 채점 결과, 대회별 접근 권한을 점검한 뒤 전환한다.

## 백업 현황

PostgreSQL 내보내기와 같은 스냅샷에서 대회별 목록과 건수를 읽어
`database/inventory.json`에 저장한다. 삭제 상태인 대회도 포함한다.
복원 검사에서 이 파일이 있으면 복원한 대회, 문제, 제출 건수를 대조한다.
스냅샷을 읽을 수 있을 때만 `last-success`를 교체한다. 최근 성공 8건의
요약과 최신 백업의 대회명, 삭제 여부, 팀·문제·제출 건수를 보관한다.
`progress.json`은 실행 중인 단계와 Restic이 보고한 처리량을 담는다.
저장 작업이 11분을 초과하면 해당 실행의 컨테이너만 정리하고 실패로 기록한다.
이 디렉터리에서 `python3 -m unittest test_backup`으로 동작을 점검한다.
