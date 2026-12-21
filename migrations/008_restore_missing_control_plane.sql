begin;
set local search_path = pg_catalog, public, extensions;
-- Restore the missing identity and source metadata. Existing rows in dependent
-- tables are retained; NOT VALID constraints enforce new writes without
-- guessing the ownership or source metadata of historical orphaned rows.
do $repair$
begin
  if to_regclass('public.profiles') is not null or
     to_regclass('public.organizations') is not null or
     to_regclass('public.target_databases') is not null then
    if to_regclass('public.profiles') is not null and
       to_regclass('public.organizations') is not null and
       to_regclass('public.target_databases') is not null then
      return;
    end if;
    raise exception 'Unexpected partial schema; inspect before repairing';
  end if;
  create table public.profiles (
    id uuid primary key references auth.users on delete cascade,
    username text not null check (username ~ '^[a-z][a-z0-9_]{2,23}$'),
    display_name text not null check (length(trim(display_name)) between 1 and 80),
    avatar_path text check (avatar_path is null or avatar_path = id::text || '/profile.webp'),
    created_at timestamptz not null default now()
  );
  create unique index profiles_handle on public.profiles(lower(username));
  create index profiles_typeahead on public.profiles using gin(username gin_trgm_ops);
  create table public.organizations (
    id uuid primary key default gen_random_uuid(),
    name text not null check(length(trim(name)) between 1 and 80),
    owner_id uuid not null references public.profiles,
    created_at timestamptz not null default now()
  );
  create table public.target_databases (
    id uuid primary key default gen_random_uuid(),
    org_id uuid not null references public.organizations on delete cascade,
    name text not null check(length(trim(name)) between 1 and 80),
    dialect text not null check(dialect in ('postgres','mysql','mariadb','snowflake','bigquery','sqlite','duckdb','clickhouse','mongodb')),
    unique(org_id,id), unique(org_id,name)
  );
  alter table public.organizations add constraint owner_is_member
    foreign key(id,owner_id) references public.memberships(org_id,user_id) deferrable initially deferred;
  alter table public.roles add constraint roles_org_id_fkey foreign key(org_id) references public.organizations on delete cascade not valid;
  alter table public.memberships add constraint memberships_org_id_fkey foreign key(org_id) references public.organizations on delete cascade not valid,
    add constraint memberships_user_id_fkey foreign key(user_id) references public.profiles on delete cascade not valid;
  alter table public.invitations add constraint invitations_org_id_fkey foreign key(org_id) references public.organizations on delete cascade not valid,
    add constraint invitations_user_id_fkey foreign key(user_id) references public.profiles on delete cascade not valid,
    add constraint invitations_invited_by_fkey foreign key(invited_by) references public.profiles not valid;
  alter table morphy_private.connection_secrets add constraint connection_secrets_database_id_fkey foreign key(database_id) references public.target_databases on delete cascade not valid;
  alter table public.database_permissions add constraint database_permissions_org_id_database_id_fkey foreign key(org_id,database_id) references public.target_databases(org_id,id) on delete cascade not valid;
  alter table public.audit_events add constraint audit_events_org_id_fkey foreign key(org_id) references public.organizations on delete cascade not valid,
    add constraint audit_events_actor_id_fkey foreign key(actor_id) references public.profiles not valid;
  alter table public.saved_queries add constraint saved_queries_org_id_database_id_fkey foreign key(org_id,database_id) references public.target_databases(org_id,id) on delete cascade not valid;
  alter table public.dashboards add constraint dashboards_org_id_database_id_fkey foreign key(org_id,database_id) references public.target_databases(org_id,id) on delete cascade not valid;
  alter table public.profiles enable row level security;
  alter table public.organizations enable row level security;
  alter table public.target_databases enable row level security;
  revoke all on public.profiles,public.organizations,public.target_databases from public,anon,authenticated;
  grant select on public.profiles,public.organizations,public.target_databases to authenticated;
  create policy read_self on public.profiles for select to authenticated using(id=(select auth.uid()));
  create policy read_organizations on public.organizations for select to authenticated using(morphy_private.member(id));
  create policy read_databases on public.target_databases for select to authenticated using (
    morphy_private.admin(org_id) or public.effective_permission(id)->>'mode' in ('QUERY_ONLY','SCHEMA_EDIT')
  );
end
$repair$;
notify pgrst, 'reload schema';
commit;
