from sqlalchemy import text


async def migrate_mysql(engine):
    async with engine.connect() as conn:
        database = await conn.scalar(text("SELECT DATABASE()"))
        if not database:
            raise RuntimeError("no MySQL database selected")
        lock = f"orderpilot:schema:{database}"
        if await conn.scalar(text("SELECT GET_LOCK(SHA2(:lock, 256), 10)"), {"lock": lock}) != 1:
            raise RuntimeError("could not acquire the OrderPilot schema lock")
        try:
            await upgrade_schema(conn)
            await conn.commit()
        finally:
            # MySQL DDL commits implicitly. Roll back unfinished DML and release
            # the connection-scoped lock before returning it to the pool.
            await conn.rollback()
            await conn.execute(text("SELECT RELEASE_LOCK(SHA2(:lock, 256))"), {"lock": lock})


async def upgrade_schema(conn):
    result = await conn.execute(text(
        "SELECT TABLE_NAME, COLUMN_NAME, CHARACTER_MAXIMUM_LENGTH, IS_NULLABLE "
        "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() "
        "AND TABLE_NAME IN ('User', 'product', 'order')"
    ))
    columns = {(row[0], row[1].lower()): (row[2], row[3]) for row in result}
    tables = {table for table, column in columns}
    if not {"User", "product", "order"} <= tables:
        raise RuntimeError("required MySQL tables are missing; initialize db/schema.sql")
    password = columns.get(("User", "hashpassword"))
    if not password or password[0] is None:
        raise RuntimeError("required MySQL column User.HashPassword is invalid")
    if password[0] < 255:
        await conn.execute(text("ALTER TABLE `User` MODIFY COLUMN `HashPassword` VARCHAR(255) NOT NULL"))
    if ("order", "quantity") not in columns:
        await conn.execute(text("ALTER TABLE `order` ADD COLUMN `quantity` BIGINT NOT NULL DEFAULT 1 AFTER `productID`"))
    request_key = columns.get(("order", "idempotencykey"))
    if not request_key:
        await conn.execute(text("ALTER TABLE `order` ADD COLUMN `idempotencyKey` VARCHAR(128) NULL AFTER `quantity`"))
    missing_key = await conn.scalar(text(
        "SELECT 1 FROM `order` WHERE `idempotencyKey` IS NULL OR `idempotencyKey`='' LIMIT 1"
    ))
    if missing_key:
        await conn.execute(text(
            "UPDATE `order` SET `idempotencyKey`=CONCAT('legacy-', `ID`) "
            "WHERE `idempotencyKey` IS NULL OR `idempotencyKey`=''"
        ))
    if not request_key or request_key[1] == "YES" or request_key[0] != 128:
        await conn.execute(text("ALTER TABLE `order` MODIFY COLUMN `idempotencyKey` VARCHAR(128) NOT NULL"))
    unique_key = await conn.scalar(text(
        "SELECT COUNT(*) FROM information_schema.STATISTICS WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='order' "
        "AND INDEX_NAME='uk_order_idempotency' AND NON_UNIQUE=0"
    ))
    if not unique_key:
        await conn.execute(text("ALTER TABLE `order` ADD UNIQUE INDEX `uk_order_idempotency` (`idempotencyKey`)"))
