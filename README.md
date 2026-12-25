# alpha-desk

국내·미국 주식의 시세, 공시, 뉴스, 거시지표를 자동으로 모아 웹 화면과 알림으로 보여 주는 개인용 시스템이다. Python 단일 구성이며 외부 API는 어댑터 방식으로 연결한다. 현재는 프로젝트 뼈대(M1)를 만드는 단계다.

## 실행 방법

Python 3.14와 [uv](https://docs.astral.sh/uv/)가 필요하다. 명령은 프로젝트 루트에서 실행한다.

```bash
uv sync                               # 의존성 설치 (.venv)
cp .env.example .env                  # DB_PATH 등 값을 채운다 (예: DB_PATH=data/alpha.db)
uv run python -m alpha_desk serve     # 서버 실행
uv run python -m alpha_desk run <작업>  # 작업 하나 실행
```

검사와 테스트는 `uv run ruff check .`, `uv run ruff format --check .`, `uv run pytest`다.

## 문서

- [설계 문서](docs/AN01_design.md)
- [개발 계획](docs/PM01_plan.md)
- [코딩 규칙](docs/DE01_conventions.md)

## 라이선스

[AGPL-3.0-or-later](LICENSE)
