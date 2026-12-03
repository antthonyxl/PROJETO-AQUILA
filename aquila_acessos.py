"""Gestão de usuários, perfis e resolução de escopo (Região, Distrito, Loja, Rede)."""
from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path

import psycopg
from psycopg import errors as pg_errors

from aquila_seguranca import gerar_hash_senha, simular_verificacao_senha, verificar_senha

LOG = logging.getLogger("aquila.acessos")

REGEX_LOGIN = re.compile(r"^[a-z0-9._@-]{3,64}$")
REGEX_CODIGO_LOJA = re.compile(r"^\s*(\d{3})")

PERFIS: dict[str, dict[str, str]] = {
    "loja": {
        "rotulo": "Loja (Gerente / Operação)",
        "curto": "Loja",
        "tipo_escopo": "loja",
        "descricao": "Visualiza exclusivamente a(s) loja(s) vinculada(s).",
    },
    "distrital": {
        "rotulo": "Distrital",
        "curto": "Distrital",
        "tipo_escopo": "distrito",
        "descricao": "Visualiza exclusivamente as lojas do(s) distrito(s) vinculado(s).",
    },
    "regional": {
        "rotulo": "Regional",
        "curto": "Regional",
        "tipo_escopo": "regiao",
        "descricao": "Visualiza exclusivamente as lojas da(s) região(ões) vinculada(s).",
    },
    "diretoria": {
        "rotulo": "Diretoria (Rede inteira)",
        "curto": "Diretoria",
        "tipo_escopo": "rede",
        "descricao": "Visualiza todas as lojas da rede, sem acesso à Administração.",
    },
    "admin": {
        "rotulo": "Administrador",
        "curto": "Administrador",
        "tipo_escopo": "rede",
        "descricao": "Acesso integral à rede, importação de bases, metas e controle de acessos.",
    },
}


def extrair_codigo_loja(valor: str) -> str:
    """Extrai o código de 3 dígitos no início da empresa/loja (ex.: '001-CARPINA' -> '001')."""
    encontrado = REGEX_CODIGO_LOJA.match(str(valor or ""))
    return encontrado.group(1) if encontrado else str(valor or "").strip()


def normalizar_login(usuario: str) -> str:
    """Normaliza o identificador de login para minúsculas sem espaços nas bordas."""
    return (usuario or "").strip().lower()


def validar_dados_usuario(
    usuario: str,
    nome_exibicao: str,
    perfil: str,
    valores_escopo: Sequence[str],
    admin_master: str = "",
) -> tuple[str, str, str, str, list[str]]:
    """Valida campos cadastrais e garante coerência estrita entre perfil e escopo."""
    login = normalizar_login(usuario)
    if not REGEX_LOGIN.fullmatch(login):
        raise ValueError("Login inválido. Use de 3 a 64 caracteres (letras, números, ponto, hífen, _ ou @).")
    if admin_master and login == normalizar_login(admin_master):
        raise ValueError("Este login é reservado ao Super Administrador configurado no Secrets.")

    nome = (nome_exibicao or "").strip()
    if len(nome) < 2 or len(nome) > 80:
        raise ValueError("Informe um nome de exibição entre 2 e 80 caracteres.")

    if perfil not in PERFIS:
        raise ValueError("Nível de acesso inválido.")

    tipo_escopo = PERFIS[perfil]["tipo_escopo"]
    limpos: list[str] = []
    vistos: set[str] = set()
    for item in valores_escopo or ():
        texto = str(item or "").strip()
        if not texto:
            continue
        if tipo_escopo == "loja":
            codigo = extrair_codigo_loja(texto)
            if re.fullmatch(r"\d{1,3}", codigo):
                texto = codigo.zfill(3)
        if texto not in vistos:
            vistos.add(texto)
            limpos.append(texto)

    if tipo_escopo == "rede":
        limpos = []
    elif not limpos:
        rotulo_escopo = {"regiao": "uma Região", "distrito": "um Distrito", "loja": "uma Loja"}[tipo_escopo]
        raise ValueError(f"Selecione pelo menos {rotulo_escopo} para o perfil {PERFIS[perfil]['curto']}.")

    return login, nome, perfil, tipo_escopo, limpos


def validar_nova_senha(senha: str, confirmar: str, perfil: str) -> str:
    """Exige confirmação e comprimento mínimo adequado ao privilégio do perfil."""
    minimo = 12 if perfil == "admin" else 8
    if not senha or len(senha) < minimo:
        raise ValueError(f"A senha para o perfil {PERFIS.get(perfil, {}).get('curto', perfil)} deve ter pelo menos {minimo} caracteres.")
    if len(senha) > 128:
        raise ValueError("A senha não pode exceder 128 caracteres.")
    if senha != confirmar:
        raise ValueError("A confirmação de senha não confere.")
    return gerar_hash_senha(senha)


def identidade_super_admin(admin_user: str) -> dict:
    """Constrói o objeto de sessão do Super Administrador do secrets.toml."""
    return {
        "usuario": admin_user.strip(),
        "nome": admin_user.strip(),
        "perfil": "admin",
        "tipo_escopo": "rede",
        "valores_escopo": (),
        "origem_auth": "secrets",
    }


def usuario_eh_admin(identidade: Mapping | None) -> bool:
    """Indica se o usuário autenticado possui perfil administrativo."""
    return bool(identidade and identidade.get("perfil") == "admin")


def usuario_tem_escopo_restrito(identidade: Mapping | None) -> bool:
    """Indica se o usuário está restrito a Região, Distrito ou Loja (não vê a rede inteira)."""
    if not identidade:
        return True
    return identidade.get("tipo_escopo") != "rede"


def resumo_escopo_usuario(identidade: Mapping | None) -> str:
    """Gera descrição amigável do nível e escopo ativo do usuário."""
    if not identidade:
        return "Sessão não autenticada"
    tipo = identidade.get("tipo_escopo", "rede")
    valores = tuple(identidade.get("valores_escopo") or ())
    if tipo == "rede":
        return "Rede inteira (todas as lojas)"
    prefixo = {"regiao": "Região", "distrito": "Distrito", "loja": "Loja"}.get(tipo, "Escopo")
    if len(valores) <= 2:
        return f"{prefixo}: {', '.join(valores)}"
    return f"{prefixo}: {', '.join(valores[:2])} (+{len(valores) - 2})"


def resolver_codigos_permitidos(
    identidade: Mapping | None,
    hierarquia: Mapping[str, Mapping[str, str]],
) -> set[str] | None:
    """Retorna None para acesso de rede inteira, ou o conjunto de códigos/identificadores autorizados."""
    if not identidade:
        return set()
    tipo = identidade.get("tipo_escopo")
    if tipo == "rede":
        return None

    alvos = {str(v).strip() for v in (identidade.get("valores_escopo") or ()) if str(v).strip()}
    if not alvos:
        return set()

    if tipo == "loja":
        codigos: set[str] = set()
        for item in alvos:
            cod = extrair_codigo_loja(item)
            codigos.add(cod.zfill(3) if re.fullmatch(r"\d{1,3}", cod) else item)
        return codigos

    campo = "regiao" if tipo == "regiao" else "distrito" if tipo == "distrito" else None
    if campo is None:
        return set()

    alvos_upper = {v.upper() for v in alvos}
    return {
        codigo
        for codigo, meta in (hierarquia or {}).items()
        if str(meta.get(campo, "")).strip().upper() in alvos_upper
    }


def filtrar_empresas_autorizadas(
    empresas_base: Sequence[str],
    identidade: Mapping | None,
    hierarquia: Mapping[str, Mapping[str, str]],
) -> list[str]:
    """Filtra a lista de empresas da base preservando apenas unidades dentro do escopo do usuário."""
    codigos = resolver_codigos_permitidos(identidade, hierarquia)
    if codigos is None:
        return list(empresas_base)
    if not codigos:
        return []
    autorizadas = []
    for emp in empresas_base:
        cod = extrair_codigo_loja(emp)
        if cod in codigos or emp in codigos:
            autorizadas.append(emp)
    return autorizadas


def restringir_selecao_empresas(
    selecionadas: Sequence[str],
    empresas_autorizadas: Sequence[str],
    escopo_restrito: bool,
) -> tuple[tuple[str, ...], bool]:
    """Garante no servidor que a seleção de lojas nunca ultrapasse as empresas autorizadas.

    Retorna `(lojas_aplicadas, exigir_filtro_fechado)`. Quando `exigir_filtro_fechado`
    é True e `lojas_aplicadas` está vazio, a SQL deve aplicar `WHERE FALSE`.
    """
    autorizadas_lista = tuple(empresas_autorizadas)
    autorizadas_set = set(autorizadas_lista)

    if selecionadas:
        intersecao = tuple(loja for loja in selecionadas if loja in autorizadas_set)
        return intersecao, True

    if escopo_restrito:
        return autorizadas_lista, True

    return (), False


# ---------------------------------------------------------------------------
# Operações de banco de dados (PostgreSQL / Supabase)
# ---------------------------------------------------------------------------

def tabela_usuarios_instalada(db_url: str) -> bool:
    """Verifica se a tabela public.pdv_usuarios já existe no banco."""
    with psycopg.connect(db_url, connect_timeout=10) as con:
        row = con.execute("SELECT to_regclass('public.pdv_usuarios')").fetchone()
        return bool(row and row[0] is not None)


def inicializar_schema_usuarios(db_url: str) -> None:
    """Executa o script idempotente sql/004_usuarios_rbac.sql no banco configurado."""
    caminho_sql = Path(__file__).resolve().parent / "sql" / "004_usuarios_rbac.sql"
    script = caminho_sql.read_text(encoding="utf-8")
    with psycopg.connect(db_url, connect_timeout=10) as con:
        con.execute(script)
        con.commit()


def autenticar_usuario_banco(db_url: str, usuario: str, senha: str) -> dict | None:
    """Autentica um usuário cadastrado em public.pdv_usuarios em tempo constante."""
    login = normalizar_login(usuario)
    if not login:
        simular_verificacao_senha(senha)
        return None
    try:
        with psycopg.connect(db_url, connect_timeout=10) as con:
            row = con.execute(
                """
                SELECT usuario, nome_exibicao, senha_hash, perfil, tipo_escopo, valores_escopo, ativo
                FROM public.pdv_usuarios
                WHERE usuario = %s
                """,
                (login,),
            ).fetchone()
    except pg_errors.UndefinedTable:
        # Tabela ainda não criada no Supabase: mantém login do super-admin funcional sem vazar tempo.
        simular_verificacao_senha(senha)
        return None

    if not row:
        simular_verificacao_senha(senha)
        return None

    db_usuario, nome, senha_hash, perfil, tipo_escopo, valores_escopo, ativo = row
    senha_ok = verificar_senha(senha or "", senha_hash)
    if not ativo or not senha_ok:
        return None

    return {
        "usuario": db_usuario,
        "nome": nome,
        "perfil": perfil,
        "tipo_escopo": tipo_escopo,
        "valores_escopo": tuple(valores_escopo or ()),
        "origem_auth": "banco",
    }


def carregar_identidade_ativa(db_url: str, usuario: str) -> dict | None:
    """Revalida no banco se o usuário continua ativo e obtém seu perfil/escopo atualizado."""
    login = normalizar_login(usuario)
    if not login:
        return None
    try:
        with psycopg.connect(db_url, connect_timeout=10) as con:
            row = con.execute(
                """
                SELECT usuario, nome_exibicao, perfil, tipo_escopo, valores_escopo, ativo
                FROM public.pdv_usuarios
                WHERE usuario = %s
                """,
                (login,),
            ).fetchone()
    except pg_errors.UndefinedTable:
        return None

    if not row or not row[5]:
        return None

    return {
        "usuario": row[0],
        "nome": row[1],
        "perfil": row[2],
        "tipo_escopo": row[3],
        "valores_escopo": tuple(row[4] or ()),
        "origem_auth": "banco",
    }


def listar_usuarios(db_url: str) -> list[dict]:
    """Retorna os usuários cadastrados ordenados por nome, sem expor hashes de senha."""
    with psycopg.connect(db_url, connect_timeout=10) as con:
        rows = con.execute(
            """
            SELECT id, usuario, nome_exibicao, perfil, tipo_escopo, valores_escopo, ativo, criado_por, atualizado_em
            FROM public.pdv_usuarios
            ORDER BY ativo DESC, nome_exibicao ASC, usuario ASC
            """
        ).fetchall()
    return [
        {
            "id": str(r[0]),
            "usuario": r[1],
            "nome": r[2],
            "perfil": r[3],
            "tipo_escopo": r[4],
            "valores_escopo": tuple(r[5] or ()),
            "ativo": bool(r[6]),
            "criado_por": r[7],
            "atualizado_em": r[8],
        }
        for r in rows
    ]


def listar_auditoria_usuarios(db_url: str, limite: int = 30) -> list[tuple]:
    """Lista os eventos recentes de auditoria de acessos."""
    with psycopg.connect(db_url, connect_timeout=10) as con:
        return con.execute(
            """
            SELECT criado_em, acao, usuario_alvo, realizado_por, COALESCE(detalhes, '—')
            FROM public.pdv_auditoria_usuarios
            ORDER BY id DESC
            LIMIT %s
            """,
            (int(limite),),
        ).fetchall()


def criar_usuario(
    db_url: str,
    usuario: str,
    nome_exibicao: str,
    perfil: str,
    valores_escopo: Sequence[str],
    senha: str,
    confirmar_senha: str,
    realizado_por: str,
    admin_master: str = "",
) -> str:
    """Valida e cadastra um novo usuário com escopo pré-configurado e registro de auditoria."""
    login, nome, perfil_ok, tipo_escopo, escopo_ok = validar_dados_usuario(
        usuario, nome_exibicao, perfil, valores_escopo, admin_master=admin_master
    )
    senha_hash = validar_nova_senha(senha, confirmar_senha, perfil_ok)
    novo_id = uuid.uuid4()
    detalhe = f"perfil={perfil_ok}; escopo={tipo_escopo}:{','.join(escopo_ok) or 'rede'}"

    try:
        with psycopg.connect(db_url, connect_timeout=10) as con:
            with con.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO public.pdv_usuarios
                        (id, usuario, nome_exibicao, senha_hash, perfil, tipo_escopo, valores_escopo, ativo, criado_por)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, true, %s)
                    """,
                    (novo_id, login, nome, senha_hash, perfil_ok, tipo_escopo, escopo_ok, realizado_por),
                )
                cur.execute(
                    """
                    INSERT INTO public.pdv_auditoria_usuarios (acao, usuario_alvo, detalhes, realizado_por)
                    VALUES ('criar', %s, %s, %s)
                    """,
                    (login, detalhe, realizado_por),
                )
            con.commit()
    except pg_errors.UniqueViolation as erro:
        raise ValueError(f"Já existe um usuário cadastrado com o login '{login}'.") from erro

    return login


def atualizar_usuario_escopo(
    db_url: str,
    usuario_alvo: str,
    nome_exibicao: str,
    perfil: str,
    valores_escopo: Sequence[str],
    realizado_por: str,
    admin_master: str = "",
) -> None:
    """Atualiza nome, nível de acesso e filtro pré-configurado de um usuário existente."""
    login, nome, perfil_ok, tipo_escopo, escopo_ok = validar_dados_usuario(
        usuario_alvo, nome_exibicao, perfil, valores_escopo, admin_master=admin_master
    )
    if login == normalizar_login(realizado_por) and perfil_ok != "admin":
        raise ValueError("Você não pode remover seu próprio privilégio de Administrador.")

    detalhe = f"perfil={perfil_ok}; escopo={tipo_escopo}:{','.join(escopo_ok) or 'rede'}"
    with psycopg.connect(db_url, connect_timeout=10) as con:
        with con.cursor() as cur:
            cur.execute(
                """
                UPDATE public.pdv_usuarios
                SET nome_exibicao = %s,
                    perfil = %s,
                    tipo_escopo = %s,
                    valores_escopo = %s,
                    atualizado_em = now()
                WHERE usuario = %s
                """,
                (nome, perfil_ok, tipo_escopo, escopo_ok, login),
            )
            if cur.rowcount == 0:
                raise ValueError("Usuário não encontrado.")
            cur.execute(
                """
                INSERT INTO public.pdv_auditoria_usuarios (acao, usuario_alvo, detalhes, realizado_por)
                VALUES ('atualizar_escopo', %s, %s, %s)
                """,
                (login, detalhe, realizado_por),
            )
        con.commit()


def alterar_status_usuario(db_url: str, usuario_alvo: str, ativo: bool, realizado_por: str) -> None:
    """Ativa ou desativa um usuário (bloqueia autodesativação)."""
    login = normalizar_login(usuario_alvo)
    if not ativo and login == normalizar_login(realizado_por):
        raise ValueError("Você não pode desativar o seu próprio usuário.")

    acao = "ativar" if ativo else "desativar"
    with psycopg.connect(db_url, connect_timeout=10) as con:
        with con.cursor() as cur:
            cur.execute(
                "UPDATE public.pdv_usuarios SET ativo = %s, atualizado_em = now() WHERE usuario = %s",
                (bool(ativo), login),
            )
            if cur.rowcount == 0:
                raise ValueError("Usuário não encontrado.")
            cur.execute(
                """
                INSERT INTO public.pdv_auditoria_usuarios (acao, usuario_alvo, detalhes, realizado_por)
                VALUES (%s, %s, %s, %s)
                """,
                (acao, login, f"ativo={bool(ativo)}", realizado_por),
            )
        con.commit()


def redefinir_senha_usuario(
    db_url: str,
    usuario_alvo: str,
    perfil_atual: str,
    nova_senha: str,
    confirmar_senha: str,
    realizado_por: str,
) -> None:
    """Redefine a senha de um usuário mantendo o requisito mínimo do perfil."""
    login = normalizar_login(usuario_alvo)
    senha_hash = validar_nova_senha(nova_senha, confirmar_senha, perfil_atual)
    with psycopg.connect(db_url, connect_timeout=10) as con:
        with con.cursor() as cur:
            cur.execute(
                "UPDATE public.pdv_usuarios SET senha_hash = %s, atualizado_em = now() WHERE usuario = %s",
                (senha_hash, login),
            )
            if cur.rowcount == 0:
                raise ValueError("Usuário não encontrado.")
            cur.execute(
                """
                INSERT INTO public.pdv_auditoria_usuarios (acao, usuario_alvo, detalhes, realizado_por)
                VALUES ('redefinir_senha', %s, 'Hash PBKDF2 atualizado', %s)
                """,
                (login, realizado_por),
            )
        con.commit()


def excluir_usuario(db_url: str, usuario_alvo: str, realizado_por: str) -> None:
    """Remove permanentemente um usuário cadastrado (bloqueia autoexclusão)."""
    login = normalizar_login(usuario_alvo)
    if login == normalizar_login(realizado_por):
        raise ValueError("Você não pode excluir o seu próprio usuário.")

    with psycopg.connect(db_url, connect_timeout=10) as con:
        with con.cursor() as cur:
            cur.execute("DELETE FROM public.pdv_usuarios WHERE usuario = %s", (login,))
            if cur.rowcount == 0:
                raise ValueError("Usuário não encontrado.")
            cur.execute(
                """
                INSERT INTO public.pdv_auditoria_usuarios (acao, usuario_alvo, detalhes, realizado_por)
                VALUES ('excluir', %s, 'Cadastro removido', %s)
                """,
                (login, realizado_por),
            )
        con.commit()
