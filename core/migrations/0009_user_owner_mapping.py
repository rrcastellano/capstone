from django.db import migrations


def create_user_owner_table(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    if vendor == "postgresql":
        schema_editor.execute(
            """
            CREATE TABLE IF NOT EXISTS public.core_user_owner (
                user_id INTEGER PRIMARY KEY REFERENCES public.auth_user(id) ON DELETE CASCADE,
                owner_id UUID NOT NULL UNIQUE,
                revoked_before BIGINT NOT NULL DEFAULT 0,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );

            -- Preenche mapeamento inicial a partir de core_recharge (se a coluna owner_id existir)
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema = 'public' AND table_name = 'core_recharge' AND column_name = 'owner_id'
                ) THEN
                    INSERT INTO public.core_user_owner (user_id, owner_id)
                    SELECT DISTINCT ON (user_id) user_id, owner_id
                    FROM public.core_recharge
                    WHERE user_id IS NOT NULL AND owner_id IS NOT NULL
                    ORDER BY user_id, id
                    ON CONFLICT DO NOTHING;

                    -- Trigger para preencher owner_id automaticamente quando o site web Django cria uma recarga
                    CREATE OR REPLACE FUNCTION public.fill_recharge_owner_id()
                    RETURNS TRIGGER AS $fn$
                    DECLARE
                        mapped_owner UUID;
                    BEGIN
                        IF NEW.owner_id IS NULL AND NEW.user_id IS NOT NULL THEN
                            SELECT owner_id INTO mapped_owner
                            FROM public.core_user_owner
                            WHERE user_id = NEW.user_id;
                            IF mapped_owner IS NOT NULL THEN
                                NEW.owner_id := mapped_owner;
                            END IF;
                        END IF;
                        RETURN NEW;
                    END;
                    $fn$ LANGUAGE plpgsql;

                    DROP TRIGGER IF EXISTS trg_fill_recharge_owner_id ON public.core_recharge;
                    CREATE TRIGGER trg_fill_recharge_owner_id
                        BEFORE INSERT ON public.core_recharge
                        FOR EACH ROW
                        EXECUTE FUNCTION public.fill_recharge_owner_id();
                END IF;
            END $$;
            """,
            params=None,
        )
    else:
        schema_editor.execute(
            """
            CREATE TABLE IF NOT EXISTS core_user_owner (
                user_id INTEGER PRIMARY KEY REFERENCES auth_user(id) ON DELETE CASCADE,
                owner_id TEXT NOT NULL UNIQUE,
                revoked_before INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            """,
            params=None,
        )


def drop_user_owner_table(apps, schema_editor):
    schema_editor.execute("DROP TABLE IF EXISTS core_user_owner;", params=None)


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0008_alter_recharge_tipo_recarga"),
        ("auth", "0012_alter_user_first_name_max_length"),
    ]

    operations = [
        migrations.RunPython(create_user_owner_table, drop_user_owner_table),
    ]
