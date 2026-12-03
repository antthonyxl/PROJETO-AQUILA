-- ÁQUILA: Controle de Acessos (RBAC) com escopo pré-configurado por Rede, Região, Distrito ou Loja.
-- Execute uma vez no SQL Editor do Supabase (ou inicialize pela aba Administração -> Acessos).

CREATE TABLE IF NOT EXISTS public.pdv_usuarios (
    id uuid PRIMARY KEY,
    usuario text NOT NULL UNIQUE,
    nome_exibicao text NOT NULL,
    senha_hash text NOT NULL,
    perfil text NOT NULL CHECK (perfil IN ('admin', 'diretoria', 'regional', 'distrital', 'loja')),
    tipo_escopo text NOT NULL CHECK (tipo_escopo IN ('rede', 'regiao', 'distrito', 'loja')),
    valores_escopo text[] NOT NULL DEFAULT '{}',
    ativo boolean NOT NULL DEFAULT true,
    criado_por text NOT NULL,
    criado_em timestamptz NOT NULL DEFAULT now(),
    atualizado_em timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT pdv_usuarios_login_formato CHECK (usuario = lower(btrim(usuario)) AND char_length(usuario) BETWEEN 3 AND 64),
    CONSTRAINT pdv_usuarios_escopo_coerente CHECK (
        (perfil IN ('admin', 'diretoria') AND tipo_escopo = 'rede' AND cardinality(valores_escopo) = 0)
        OR (perfil = 'regional' AND tipo_escopo = 'regiao' AND cardinality(valores_escopo) >= 1)
        OR (perfil = 'distrital' AND tipo_escopo = 'distrito' AND cardinality(valores_escopo) >= 1)
        OR (perfil = 'loja' AND tipo_escopo = 'loja' AND cardinality(valores_escopo) >= 1)
    )
);

CREATE INDEX IF NOT EXISTS pdv_usuarios_ativo_idx ON public.pdv_usuarios (ativo, perfil);

CREATE TABLE IF NOT EXISTS public.pdv_auditoria_usuarios (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    acao text NOT NULL,
    usuario_alvo text NOT NULL,
    detalhes text,
    realizado_por text NOT NULL,
    criado_em timestamptz NOT NULL DEFAULT now()
);

-- Segurança: bloquear exposição na API pública (PostgREST) do Supabase.
ALTER TABLE public.pdv_usuarios ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.pdv_auditoria_usuarios ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.pdv_usuarios, public.pdv_auditoria_usuarios FROM PUBLIC, anon, authenticated;
