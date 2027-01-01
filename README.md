# alpha-desk

국내·미국 주식의 시세, 공시, 뉴스, 거시지표를 자동으로 모아 웹 화면과 알림으로 보여 주는 개인용 시스템이다. Python 단일 구성이며 외부 API는 어댑터 방식으로 연결한다.
## 실행 방법

Python 3.14와 [uv](https://docs.astral.sh/uv/)가 필요하다. 명령은 프로젝트 루트에서 실행한다.

```bash
uv sync                               # 의존성 설치 (.venv)
cp .env.example .env                  # DB_PATH 등 값을 채운다 (예: DB_PATH=data/alpha.db)
uv run python -m alpha_desk serve     # 서버 실행
uv run python -m alpha_desk run <작업>  # 작업 하나 실행
```

검사와 테스트는 `uv run ruff check .`, `uv run ruff format --check .`, `uv run pytest`다.

## 배포

개인 서버(리눅스 x86-64, Docker)에 올리는 절차다. 예시 주소는 `desk.example.com`이다.

### 구성

- 컨테이너는 앱과 cloudflared 둘이다. 호스트 포트를 열지 않고 밖에서는 Cloudflare 터널로만 들어온다.
- 서버의 `~/alpha-desk/`에 `compose.yaml`, `.env`, `data/`를 둔다. 데이터는 `data/` 하나에 모인다(`alpha.db`, `backup/`, `cache/`).

### 1. 이미지 만들기와 옮기기

```bash
# WSL, 프로젝트 루트
docker build -t alpha-desk:latest .
docker save alpha-desk:latest | gzip > alpha-desk.tar.gz   # 약 130MB
scp alpha-desk.tar.gz compose.yaml <서버>:alpha-desk/
# 서버, ~/alpha-desk
docker load < alpha-desk.tar.gz
```

### 2. 서버 폴더

`data/`는 **미리 만든다**(`mkdir data`). 없으면 Docker가 root 소유로 만들어 앱이 `unable to open database file`로 뜨지 못한다. 앱은 uid 1000으로 돈다. 서버 사용자의 uid가 1000이 아니면 소유자를 맞춘다.

```bash
docker run --rm --network none -u 0 -v "$PWD/data:/d" alpha-desk:latest chown 1000:1000 /d
```

### 3. `.env`

WSL의 `.env`를 옮겨 권한을 600으로 두고(`chmod 600 .env`) 두 값을 넣는다.

| 항목 | 값 |
|---|---|
| `BASE_URL` | 공개 주소. `https://desk.example.com`처럼 `https://`로 시작하고 끝에 `/`가 없다. 틀리면 관리 화면의 저장이 모두 403이다 |
| `TUNNEL_TOKEN` | Cloudflare 터널 토큰 |

- `DB_PATH`, `BACKUP_DIR`, `WEB_HOST`, `WEB_PORT`, `FORWARDED_ALLOW_IPS`는 `.env`에 무엇이 있든 `compose.yaml`의 값으로 덮인다.
- 값에 `$`가 있으면 작은따옴표로 감싼다. compose가 `$` 뒤를 변수로 풀어 값이 잘린다(`ab$cd`는 `ab`, `'ab$cd'`는 그대로).
- `docker compose config`는 값을 화면에 찍는다. 확인할 때는 `-q`를 붙인다.

### 4. DB 옮기기

WSL의 서버를 멈춘 뒤 백업 작업으로 파일 하나짜리 사본을 만들어 서버의 `data/alpha.db`로 복사한다(`-wal`·`-shm`은 옮기지 않는다). `BACKUP_DIR`이 DB와 같은 폴더면 거절된다.

```bash
BACKUP_DIR=.tmp/move uv run python -m alpha_desk run backup   # .tmp/move/alpha-YYYYMMDD.db
```

### 5. Cloudflare

순서를 지킨다. Access를 먼저 걸고 호스트 이름을 잇는다(바뀌면 잠깐 공개된다). 관리 동작은 모두 `/admin/` 아래에 있다.

| 순서 | 화면 | 설정 |
|---|---|---|
| 1 | Access 응용 프로그램(사이트 전체) | 호스트 이름만. 볼 사람의 이메일을 허용한다 |
| 2 | Access 응용 프로그램(관리) | 같은 호스트 이름과 경로 `admin`. 본인 이메일만 허용한다 |
| 3 | 터널의 공개 호스트 이름 | 서비스 `HTTP`, 주소 `app:8000` |

### 6. 첫 실행과 확인

```bash
docker compose up -d
docker compose ps            # 앱이 healthy가 된 뒤 cloudflared가 뜬다(오래된 Docker는 1분쯤)
docker compose logs -f app
ls data/backup               # 첫 실행 때 백업이 한 번 만들어진다
```

- 공개 주소로 접속해 관리의 수집 상태를 본다. 처음 켜면 놓친 작업이 한꺼번에 돈다.
- 키움 REST API의 접속 IP를 서버의 공인 IP로 등록한다.
- **서버를 켠 뒤에는 WSL에서 `serve`를 켜지 않는다.** 같은 키와 봇으로 수집과 발송이 두 번 일어난다.

### 백업과 복구

매일 04:30에 `data/backup/alpha-YYYYMMDD.db`를 만들고 최근 14개를 둔다. 같은 디스크에 있으므로 디스크 고장에 대비하려면 `data/backup`을 가끔 다른 곳에 복사한다.

```bash
docker compose exec app python -m alpha_desk run backup   # 수동 백업
# 복구. 옛 -wal·-shm을 남겨 두면 안 된다
docker compose stop app
mkdir -p data/before-restore
mv data/alpha.db data/alpha.db-wal data/alpha.db-shm data/before-restore/   # 있는 것만
cp data/backup/alpha-YYYYMMDD.db data/alpha.db
docker compose start app
```

### 갱신과 되돌리기

```bash
docker tag alpha-desk:latest alpha-desk:prev
docker compose exec app python -m alpha_desk run backup
docker load < alpha-desk.tar.gz
docker compose up -d
# 되돌리기
docker tag alpha-desk:prev alpha-desk:latest && docker compose up -d
```

DB 구조가 바뀐 갱신이었으면 되돌린 뒤 갱신 전 백업으로 복구한다.

### 알아 둘 것

- 시작 직후 5초 안에 멈추면 40초를 기다린 뒤 강제 종료된다(DB는 안전하다). 수집 중에 멈추면 최대 30초를 기다린다.
- 백업 실패는 메시지로 오지 않는다. 메뉴의 수집 실패 표시로만 보인다.
- 서버에서 직접 확인할 것: 사이트 정책만 통과한 계정이 `/admin`에서 막히는지, 휴대폰에서 5년 치 차트의 속도, 다음 날 04:30의 백업 파일.

## 문서

- [설계 문서](docs/AN01_design.md)
- [개발 계획](docs/PM01_plan.md)
- [코딩 규칙](docs/DE01_conventions.md)

## 라이선스

[AGPL-3.0-or-later](LICENSE)
