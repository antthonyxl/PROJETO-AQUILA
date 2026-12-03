"""Testes de unidade e segurança para o modelo de acessos (RBAC) e escopos."""
import ast
import datetime as dt
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from psycopg import errors as pg_errors

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from aquila_acessos import (
    alterar_status_usuario,
    atualizar_usuario_escopo,
    autenticar_usuario_banco,
    excluir_usuario,
    filtrar_empresas_autorizadas,
    identidade_super_admin,
    restringir_selecao_empresas,
    resumo_escopo_usuario,
    usuario_eh_admin,
    usuario_tem_escopo_restrito,
    validar_dados_usuario,
    validar_nova_senha,
)
from aquila_seguranca import encerrar_sessao, iniciar_sessao, verificar_senha


HIERARQUIA_EXEMPLO = {
    "001": {"loja": "001-CARPINA", "estado": "PE", "distrito": "DIVANE LOPES", "regiao": "FERNANDO CAZZETTA"},
    "002": {"loja": "002-VIT.SA", "estado": "PE", "distrito": "DIVANE LOPES", "regiao": "FERNANDO CAZZETTA"},
    "003": {"loja": "003-ARCOVERD", "estado": "PE", "distrito": "DANILO CYSNEIROS", "regiao": "FERNANDO CAZZETTA"},
    "005": {"loja": "005-BONGI", "estado": "PE", "distrito": "ROMULO EMANUEL", "regiao": "ANTÔNIO PINHO"},
    "064": {"loja": "064-GUARABIRA", "estado": "PB", "distrito": "ANTONIO MOURA", "regiao": "CALUDIO BRETTAS"},
}
EMPRESAS_BASE = ["001-CARPINA", "002-VIT.SA", "003-ARCOVERD", "005-BONGI", "064-GUARABIRA", "999-SEM-JSON"]


def _carregar_funcao_condicoes():
    modulo = ast.parse((ROOT / "app.py").read_text(encoding="utf-8"))
    func = next(n for n in modulo.body if isinstance(n, ast.FunctionDef) and n.name == "condicoes")
    ns = {"dt": dt}
    exec(compile(ast.Module(body=[func], type_ignores=[]), "condicoes", "exec"), ns)
    return ns["condicoes"]


class AcessosRbacTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.condicoes = staticmethod(_carregar_funcao_condicoes())

    def test_validacao_perfis_e_escopos(self):
        # Loja normaliza códigos e aceita múltiplas unidades.
        login, nome, perfil, tipo, valores = validar_dados_usuario(
            "  Maria.Silva ", "Maria Silva", "loja", ["1", "005-BONGI", "001"], admin_master="novo_admin"
        )
        self.assertEqual(login, "maria.silva")
        self.assertEqual(nome, "Maria Silva")
        self.assertEqual((perfil, tipo), ("loja", "loja"))
        self.assertEqual(valores, ["001", "005"])

        # Diretoria e Admin limpam escopo para rede inteira.
        _, _, _, tipo_dir, val_dir = validar_dados_usuario("diretor1", "Diretor", "diretoria", ["DIVANE LOPES"])
        self.assertEqual((tipo_dir, val_dir), ("rede", []))

        # Perfis restritos exigem ao menos 1 item selecionado.
        for p in ("loja", "distrital", "regional"):
            with self.assertRaises(ValueError):
                validar_dados_usuario("teste.user", "Teste", p, [])

        # Bloqueia uso do login do Super Admin configurado em secrets.
        with self.assertRaises(ValueError):
            validar_dados_usuario("NOVO_ADMIN", "Outro", "admin", [], admin_master="novo_admin")

    def test_politica_senhas_por_perfil(self):
        with self.assertRaises(ValueError):
            validar_nova_senha("curta12", "curta12", "loja")
        with self.assertRaises(ValueError):
            validar_nova_senha("1234567890", "1234567890", "admin")  # admin exige >= 12
        with self.assertRaises(ValueError):
            validar_nova_senha("SenhaValida123", "OutraSenha123", "loja")

        h_loja = validar_nova_senha("SenhaLoja1", "SenhaLoja1", "loja")
        self.assertTrue(verificar_senha("SenhaLoja1", h_loja))
        h_adm = validar_nova_senha("SenhaAdminForte1!", "SenhaAdminForte1!", "admin")
        self.assertTrue(verificar_senha("SenhaAdminForte1!", h_adm))

    def test_isolamento_por_regiao_distrito_loja_e_rede(self):
        # Rede inteira (Admin / Diretoria)
        id_dir = {"usuario": "dir", "perfil": "diretoria", "tipo_escopo": "rede", "valores_escopo": ()}
        self.assertFalse(usuario_eh_admin(id_dir))
        self.assertFalse(usuario_tem_escopo_restrito(id_dir))
        self.assertEqual(filtrar_empresas_autorizadas(EMPRESAS_BASE, id_dir, HIERARQUIA_EXEMPLO), EMPRESAS_BASE)

        # Regional
        id_reg = {"usuario": "reg", "perfil": "regional", "tipo_escopo": "regiao", "valores_escopo": ("FERNANDO CAZZETTA",)}
        self.assertTrue(usuario_tem_escopo_restrito(id_reg))
        self.assertEqual(
            filtrar_empresas_autorizadas(EMPRESAS_BASE, id_reg, HIERARQUIA_EXEMPLO),
            ["001-CARPINA", "002-VIT.SA", "003-ARCOVERD"],
        )

        # Distrital (múltiplos distritos)
        id_dist = {
            "usuario": "dist",
            "perfil": "distrital",
            "tipo_escopo": "distrito",
            "valores_escopo": ("DIVANE LOPES", "ANTONIO MOURA"),
        }
        self.assertEqual(
            filtrar_empresas_autorizadas(EMPRESAS_BASE, id_dist, HIERARQUIA_EXEMPLO),
            ["001-CARPINA", "002-VIT.SA", "064-GUARABIRA"],
        )

        # Loja única e loja sem JSON por código
        id_loja = {"usuario": "ger", "perfil": "loja", "tipo_escopo": "loja", "valores_escopo": ("005", "999")}
        self.assertEqual(
            filtrar_empresas_autorizadas(EMPRESAS_BASE, id_loja, HIERARQUIA_EXEMPLO),
            ["005-BONGI", "999-SEM-JSON"],
        )
        self.assertIn("Loja:", resumo_escopo_usuario(id_loja))

    def test_fail_closed_contra_escalacao_de_filtro_sql(self):
        autorizadas = ["001-CARPINA", "002-VIT.SA"]

        # Sem seleção manual, usuário restrito fica cravado nas suas lojas autorizadas.
        aplicadas, fechado = restringir_selecao_empresas((), autorizadas, escopo_restrito=True)
        self.assertEqual(aplicadas, ("001-CARPINA", "002-VIT.SA"))
        self.assertTrue(fechado)
        where, params = self.condicoes("Todos", "Todos", aplicadas, "Todos", fechado)
        self.assertEqual(where, "WHERE empresa = ANY(%s)")
        self.assertEqual(params, (["001-CARPINA", "002-VIT.SA"],))

        # Tentativa de selecionar loja fora do escopo resulta em WHERE FALSE (zero vazamento).
        aplicadas_inv, fechado_inv = restringir_selecao_empresas(["064-GUARABIRA"], autorizadas, escopo_restrito=True)
        self.assertEqual(aplicadas_inv, ())
        self.assertTrue(fechado_inv)
        where_inv, params_inv = self.condicoes("Todos", "Todos", aplicadas_inv, "Todos", fechado_inv)
        self.assertEqual(where_inv, "WHERE FALSE")
        self.assertEqual(params_inv, ())

        # Usuário restrito sem nenhuma loja correspondente na base também cai em WHERE FALSE.
        aplicadas_vaz, fechado_vaz = restringir_selecao_empresas((), [], escopo_restrito=True)
        where_vaz, _ = self.condicoes(2026, "Todos", aplicadas_vaz, "Todos", fechado_vaz)
        self.assertIn("FALSE", where_vaz)

    def test_protecoes_autoexclusao_autodesativacao_e_autorebaixamento(self):
        with self.assertRaises(ValueError):
            alterar_status_usuario("postgresql://x", "admin.banco", False, realizado_por="admin.banco")
        with self.assertRaises(ValueError):
            excluir_usuario("postgresql://x", "admin.banco", realizado_por="admin.banco")
        with self.assertRaises(ValueError):
            atualizar_usuario_escopo(
                "postgresql://x", "admin.banco", "Admin", "diretoria", [], realizado_por="admin.banco"
            )

    def test_autenticacao_banco_trata_inativo_e_tabela_ausente(self):
        senha_hash = validar_nova_senha("Segredo123", "Segredo123", "distrital")

        # Usuário ativo autentica com sucesso.
        con_mock = MagicMock()
        con_mock.__enter__.return_value = con_mock
        con_mock.execute.return_value.fetchone.return_value = (
            "carlos.dist",
            "Carlos",
            senha_hash,
            "distrital",
            "distrito",
            ["DIVANE LOPES"],
            True,
        )
        with patch("aquila_acessos.psycopg.connect", return_value=con_mock):
            ident = autenticar_usuario_banco("postgresql://fake", "Carlos.Dist", "Segredo123")
        self.assertIsNotNone(ident)
        self.assertEqual(ident["perfil"], "distrital")
        self.assertEqual(ident["valores_escopo"], ("DIVANE LOPES",))

        # Usuário inativo é recusado mesmo com senha correta.
        con_mock.execute.return_value.fetchone.return_value = (
            "carlos.dist",
            "Carlos",
            senha_hash,
            "distrital",
            "distrito",
            ["DIVANE LOPES"],
            False,
        )
        with patch("aquila_acessos.psycopg.connect", return_value=con_mock):
            self.assertIsNone(autenticar_usuario_banco("postgresql://fake", "carlos.dist", "Segredo123"))

        # Tabela ainda não instalada não lança erro não tratado.
        with patch("aquila_acessos.psycopg.connect", side_effect=pg_errors.UndefinedTable("missing")):
            self.assertIsNone(autenticar_usuario_banco("postgresql://fake", "qualquer", "Segredo123"))

    def test_sessao_limpa_identidade_e_filtros_no_logout(self):
        estado = {"geral_lojas": ["001-CARPINA"], "aq_filtros_cruzados": {"motivo": "Avaria"}}
        iniciar_sessao(estado, agora=500.0, identidade=identidade_super_admin("novo_admin"))
        self.assertTrue(usuario_eh_admin(estado["aq_usuario"]))
        encerrar_sessao(estado)
        self.assertNotIn("aq_usuario", estado)
        self.assertNotIn("geral_lojas", estado)
        self.assertNotIn("aq_filtros_cruzados", estado)

    def test_integridade_sintatica_arquivos_rbac(self):
        for arq in ("app.py", "aquila_acessos.py", "aquila_seguranca.py"):
            ast.parse((ROOT / arq).read_text(encoding="utf-8"))
        app_txt = (ROOT / "app.py").read_text(encoding="utf-8")
        self.assertIn("def _fragmento_criar_acesso(", app_txt)
        self.assertIn("def _fragmento_gerenciar_acesso(", app_txt)
        self.assertIn('"Gerenciar acesso existente"', app_txt)
        self.assertIn('key="exp_gerenciar_acesso"', app_txt)
        self.assertIn("def _cache_listar_usuarios(", app_txt)
        sql_rbac = (ROOT / "sql" / "004_usuarios_rbac.sql").read_text(encoding="utf-8")
        self.assertIn("ENABLE ROW LEVEL SECURITY", sql_rbac)
        self.assertIn("REVOKE ALL ON public.pdv_usuarios", sql_rbac)


if __name__ == "__main__":
    unittest.main()
