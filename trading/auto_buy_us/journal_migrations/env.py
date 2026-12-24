"""자동매수 RT1 저널 전용 Alembic 환경 (운영 DB 의 alembic/ 과 S01 저널 환경 모두와 분리).

대상은 ``config.attributes["journal_path"]`` 의 SQLite 파일 하나뿐이다. config·database 모듈을 import 하지 않는다.
버전 표는 ``abu_alembic_version``. 전체 upgrade 는 BEGIN IMMEDIATE 트랜잭션 하나라 실패하면 함께 되돌려진다.
"""
import os

from alembic import context
from sqlalchemy import create_engine, event, pool
from sqlalchemy.engine import URL

from trading.auto_buy_us.schema import VERSION_TABLE

config = context.config
journal_path = config.attributes.get("journal_path")
if not journal_path:
    raise RuntimeError("journal_path 가 지정되지 않았습니다 (scripts.auto_buy_us_journal_migrate 로 실행).")
if context.is_offline_mode():
    raise RuntimeError("저널 Migration 은 offline(SQL 출력) 모드를 지원하지 않습니다.")

# 경로를 URL 문자열에 끼워 넣으면 `?` 뒤가 쿼리로 해석되어 검사하지 않은 다른 파일이 열린다
engine = create_engine(URL.create("sqlite", database=str(journal_path)), poolclass=pool.NullPool,
                       connect_args={"isolation_level": None, "timeout": 30})


@event.listens_for(engine, "begin")
def _begin(conn):
    # pysqlite 는 DDL 앞에서 트랜잭션을 열지 않는다. 직접 BEGIN IMMEDIATE 로 DDL 까지 원자적으로 만든다.
    conn.exec_driver_sql("BEGIN IMMEDIATE")


with engine.connect() as connection:
    opened = connection.exec_driver_sql("PRAGMA database_list").fetchone()[2]
    if not opened or not os.path.samefile(opened, journal_path):
        raise RuntimeError(f"검사한 저널과 다른 파일이 열렸습니다: {opened!r} (대상 {journal_path})")
    # abu_orders 재작성(abu0002)은 foreign_keys=OFF 연결에서만 커밋된다. 이 연결에서만 끄고, 각 리비전이 커밋 전에
    # foreign_key_check·integrity_check 를 직접 수행한다. 런타임(Store.connect)은 늘 ON 이다.
    connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
    context.configure(connection=connection, target_metadata=None, version_table=VERSION_TABLE,
                      transactional_ddl=True, transaction_per_migration=False)
    with context.begin_transaction():
        context.run_migrations()
engine.dispose()
