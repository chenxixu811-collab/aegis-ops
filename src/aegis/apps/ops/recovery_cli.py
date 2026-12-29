from argparse import ArgumentParser
from uuid import UUID

from . import repository
from .service import (
    RecoveryPlanNotExecutableError,
    RecoveryPlanNotFoundError,
    reconcile_interrupted_recovery,
)


def main(argv: list[str] | None = None) -> None:
    parser = ArgumentParser(description="核对中断的恢复计划")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="列出仍在 executing 的计划")
    
    reconcile = commands.add_parser(
        "reconcile",
        help="在原 Ops 进程停止后核对指定计划",
    )
    reconcile.add_argument("--plan-id", type=UUID, required=True)
    args = parser.parse_args(argv)

    if not repository.DB_PATH.is_file():
        parser.error(
            f"找不到数据库 {repository.DB_PATH}，请从 aegis-ops 项目根目录运行"
        )

    if args.command == "list":
        plans = repository.list_executing_recovery_plans()
        if not plans:
            print("No executing recovery plans.")
        for plan in plans:
            print(
                f"plan_id={plan.plan_id} "
                f"incident_id={plan.incident_id} "
                f"service={plan.affected_service} status={plan.status}"
            )
        return

    try:
        plan = reconcile_interrupted_recovery(args.plan_id)
    except (RecoveryPlanNotFoundError, RecoveryPlanNotExecutableError) as exc:
        parser.error(f"无法核对计划：{exc}")

    print(f"plan_id={plan.plan_id} status={plan.status}")


if __name__ == "__main__":
    main()