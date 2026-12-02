# Factory persistence contract check

`mvn validate` runs `check_factory_enum_checks.py` automatically (and therefore
also runs it before `mvn package` or `mvn verify`). The check requires Python 3
and compares persisted factory enum declarations in `ProjectWorkFeature.java`
with the final matching Liquibase `CHECK` constraints. Add or update a mapping
there whenever a new persisted factory enum is introduced.
