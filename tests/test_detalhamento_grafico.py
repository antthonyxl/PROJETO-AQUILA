"""Testes para o eixo secundário % Desconto/ROB no histórico e detalhamento completo com Excel."""
import ast
import datetime as dt
import sys
import unittest
from io import BytesIO
from pathlib import Path

from openpyxl import load_workbook
import plotly.graph_objects as go

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from aquila_seguranca import sanitizar_celula_excel


def _extrair_funcoes_app(*nomes: str) -> dict:
    codigo = (ROOT / "app.py").read_text(encoding="utf-8")
    modulo = ast.parse(codigo)
    selecionadas = [
        node for node in modulo.body
        if isinstance(node, ast.FunctionDef) and node.name in set(nomes)
    ]
    # Remove decoradores (@st.cache_data / @st.fragment) para testar a lógica pura sem runtime Streamlit.
    for fn in selecionadas:
        fn.decorator_list = []
    ns = {
        "dt": dt,
        "decimal": __import__("decimal"),
        "go": go,
        "sanitizar_celula_excel": sanitizar_celula_excel,
        "TEAL": "#1E7D90",
        "LARANJA": "#EB963E",
        "TEXTO": "#10343D",
        "MUDO": "#657B84",
        "GRID": "#DCE6E9",
        "FUNDO_GRAFICO": "#FFFFFF",
        "TEMA": {"surface_alt": "#EAF0F2"},
    }
    exec(compile(ast.Module(body=selecionadas, type_ignores=[]), "app_subset", "exec"), ns)
    return ns


class GraficoEDetalhamentoTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fn = _extrair_funcoes_app(
            "numero_br",
            "brl",
            "porcentagem_rob",
            "configurar_figura",
            "fig_historico_rebaixas",
            "_escrever_aba_excel_detalhamento",
            "gerar_excel_detalhamento_aba",
            "gerar_excel_detalhamento_completo",
        )

    def test_fig_historico_rebaixas_com_linha_secundaria_rob(self):
        meses = [
            (dt.date(2026, 9, 1), 395100.0),
            (dt.date(2026, 10, 1), 301500.0),
            (dt.date(2026, 11, 1), 287200.0),
        ]
        taxas = (
            (dt.date(2026, 9, 1), 0.052),
            (dt.date(2026, 10, 1), None),  # mês sem ROB completa não inventa linha
            (dt.date(2026, 11, 1), 0.038),
        )
        fig = self.fn["fig_historico_rebaixas"](meses, taxas)
        self.assertEqual(len(fig.data), 2)
        self.assertIsInstance(fig.data[0], go.Bar)
        self.assertIsInstance(fig.data[1], go.Scatter)
        self.assertEqual(fig.data[1].yaxis, "y2")
        self.assertFalse(fig.data[1].connectgaps)
        self.assertEqual(list(fig.data[1].y), [0.052, None, 0.038])
        # Ambos os eixos iniciam em zero para evitar distorção visual.
        self.assertEqual(fig.layout.yaxis.range[0], 0)
        self.assertEqual(fig.layout.yaxis2.range[0], 0)
        self.assertEqual(fig.layout.yaxis2.side, "right")

    def test_fig_historico_rebaixas_sem_rob_mantem_apenas_barras(self):
        meses = [(dt.date(2026, 9, 1), 150000.0), (dt.date(2026, 10, 1), 120000.0)]
        fig = self.fn["fig_historico_rebaixas"](meses)
        self.assertEqual(len(fig.data), 1)
        self.assertIsInstance(fig.data[0], go.Bar)

    def test_exportacao_excel_completa_e_4_abas_sem_corte_top10(self):
        # Valida exportação de 150 produtos (> Top 10 / Top 30) e neutralização de fórmula.
        linhas_prod = tuple(
            (i, f"{i:05d}", "=CMD()" if i == 1 else f"PRODUTO {i}", 10.5, 3, 250.0, 0.01)
            for i in range(1, 151)
        )
        total_prod = (None, "—", "TOTAL (150 produtos)", 1575.0, 450, 37500.0, 1.0)
        xlsx_aba = self.fn["gerar_excel_detalhamento_aba"](
            "Produtos",
            ("#", "Código", "Produto", "Quantidade", "Registros", "Desconto (R$)", "% do total"),
            linhas_prod,
            total_prod,
            ("#,##0", None, None, "#,##0.00", "#,##0", '"R$" #,##0.00', "0.00%"),
            (8, 14, 42, 16, 14, 20, 14),
        )
        wb = load_workbook(BytesIO(xlsx_aba))
        ws = wb.active
        self.assertEqual(ws.title, "Produtos")
        # 1 cabeçalho + 150 produtos + 1 linha TOTAL = 152 linhas
        self.assertEqual(ws.max_row, 152)
        self.assertEqual(ws["C2"].value, "'=CMD()")
        self.assertEqual(ws["C152"].value, "TOTAL (150 produtos)")

        # Valida pacote consolidado com as 4 abas (Lojas, Produtos, Fiscais, Clientes)
        specs = tuple(
            {
                "titulo": nome,
                "cabecalhos": ("#", nome, "Desconto (R$)"),
                "linhas": ((1, f"Item {nome}", 100.0),),
                "total": (None, "TOTAL", 100.0),
                "formatos": ("#,##0", None, '"R$" #,##0.00'),
                "larguras": (8, 30, 18),
            }
            for nome in ("Lojas", "Produtos", "Fiscais", "Clientes")
        )
        xlsx_4 = self.fn["gerar_excel_detalhamento_completo"](specs)
        wb4 = load_workbook(BytesIO(xlsx_4))
        self.assertEqual(wb4.sheetnames, ["Lojas", "Produtos", "Fiscais", "Clientes"])

    def test_detalhamento_visao_geral_sem_cortes_legados(self):
        codigo = (ROOT / "app.py").read_text(encoding="utf-8")
        bloco_det = codigo.split('st.expander("Detalhamento operacional e clientes"', 1)[1].split(
            "def _escrever_aba_excel_detalhamento(", 1
        )[0]
        self.assertNotIn("ranking[:30]", bloco_det)
        self.assertNotIn("LIMIT 30", bloco_det)
        self.assertNotIn("LIMIT 10", bloco_det)
        self.assertIn("Notas / Cupons", bloco_det)
        self.assertIn("Itens c/ desc.", bloco_det)


if __name__ == "__main__":
    unittest.main()
