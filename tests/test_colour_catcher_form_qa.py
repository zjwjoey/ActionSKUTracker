"""3225908 has a cloth form but explicitly no cleaning function."""
import pytest
from action_tracker.localization.contracts import SourceFacts
from action_tracker.localization.qa import guard_translation
from action_tracker.localization.semantic import parse_semantic_facts

SOURCE = 'Apto para tipo de aparato: Lavadora; Apto para tipo de colada: Lavado a máquina; Apto para tipo de colada a color: Colada a color; Cantidad: 100 unidades; Función de limpieza: No; Sustancia: Paño; Tipo de cuidado del color – Colada: PREVENCIÓN DE LA PÉRDIDA DE COLOR; Uso previsto: Lavadora; Número del artículo: 3225908'
TARGET = '适用机型：洗衣机；适用洗涤类型：机洗；适用彩色衣物洗涤类型：彩色衣物；数量：100片；清洁功能：否；形态：布片；颜色护理类型—洗涤：防止掉色；预定用途：洗衣机；商品编号：3225908'
NAME = "Toallitas antitransferencia K2r Colour Catcher"


def check(target=TARGET, text=SOURCE, sku="3225908", name=NAME):
    source = SourceFacts(sku=sku, name_es=name, details_es=text)
    return guard_translation(source, {"details": target}, ("details",),
                             semantic_facts=parse_semantic_facts(source))["overall_ready"]


def test_exact_laundry_form():
    assert check()


@pytest.mark.parametrize("old,new", [
    ("清洁功能：否", "清洁功能：是"), ("形态：布片", "用途：布片"),
    ("布片", "不是布片"), ("布片", "清洁布"), ("布片", "纸片"),
    ("100片", "10片"), ("洗衣机", "洗碗机"), ("防止掉色", "促进掉色"),
])
def test_incorrect_target_blocked(old, new):
    assert not check(TARGET.replace(old, new))


def test_form_is_not_a_global_alias():
    assert not check(sku="3225909")
    assert not check(name="Paño de limpieza")
    assert not check(text=SOURCE.replace("limpieza: No", "limpieza: Sí"))
    assert not check(text=SOURCE.replace("Sustancia:", "Material:"))
    assert not check(text=SOURCE.replace("Paño", "Paño Paño"))


def test_primed_canvas_panel_not_cleaning_cloth():
    es = "Tipo de paño / panel provisto de imprimación: Lienzo tensado; Número del artículo: 3217037"
    zh = "带底涂层的画布／画板类型：绷紧画布；商品编号：3217037"
    assert check(zh, es, "3217037", "Pintar por números")
    assert not check(zh.replace("绷紧画布", "清洁布"), es, "3217037", "Pintar por números")
    assert not check(zh, es.replace("Lienzo tensado", "Paño de limpieza"), "3217037", "Pintar por números")


def test_3d_eraser_requires_explicit_source_definition():
    def ready(name="Goma 3D", desc="Figura 3D como goma de borrar", cat="Material escolar", zh="3D橡皮擦"):
        source = SourceFacts(sku="3219229", name_es=name, desc_es=desc,
                             cat1_es="Oficina y papelería", cat2_es=cat)
        return guard_translation(source, {"name": zh}, ("name",),
                                 semantic_facts=parse_semantic_facts(source))["overall_ready"]
    assert ready()
    assert not ready(desc="No es una goma de borrar")
    assert not ready(desc="")
    assert not ready(cat="Cintas")
    assert not ready(name="Goma 3D de goma")
    assert not ready(zh="3D橡皮筋")
    assert not ready(zh="3D橡胶")
