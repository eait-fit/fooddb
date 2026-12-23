"""The migration chain keeps exactly one head. Two revisions revising the same parent would
split it, `alembic upgrade head` would then fail with multiple heads and `fooddb migrate`
would stop every deploy until a merge migration or a repointed down_revision fixed it.
No database: this reads the script files only, so it runs under plain `uv run pytest` too."""

from alembic.config import Config
from alembic.script import ScriptDirectory


def test_the_migrations_have_exactly_one_head():
    heads = ScriptDirectory.from_config(Config("alembic.ini")).get_heads()
    assert len(heads) == 1, f"multiple migration heads: {heads}"
