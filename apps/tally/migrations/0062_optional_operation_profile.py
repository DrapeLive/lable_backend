from importlib import import_module

from django.db import migrations

authority = import_module("apps.tally.migrations.0061_optional_execution_authority")


def profile_sql(sql):
    return sql.replace("optional_execution", "optional_operation_profile").replace(
        "OPTIONAL_EXECUTION_REVIEW", "OPTIONAL_OPERATION_PROFILE",
    ).replace("Optional execution decisions", "Optional operation profiles")


class Migration(migrations.Migration):
    dependencies = [("tally", "0061_optional_execution_authority")]
    operations = [authority.PostgresSQL(profile_sql(authority.FORWARD), profile_sql(authority.REVERSE))]
