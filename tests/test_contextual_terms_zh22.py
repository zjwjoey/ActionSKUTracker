from types import SimpleNamespace
from action_tracker.localization.qa import _contextual_term

CASES = [('2576383',
  'name',
  'MMMAX',
  'SERIES',
  ['Milka MMMAX Oreo',
   'Comer y beber',
   'Chocolate',
   '300 gramos',
   'Chocolate con leche de los Alpes\n'
   'Disponible en otros sabores\n'
   'Esta barrita grande de chocolate está rellena de galletas Oreo con crema.',
   'Carbohidratos: 56 g; Combinación de chocolate / azúcar: Chocolate con otros ingredientes / relleno; Consejos sobre '
   'conservación: Conservar en un lugar fresco y seco; Contenido: 300 g; De los cuales azúcares: 48 g; De los cuales saturados: '
   '19 g; Energía: 556 kcal; Fibras: 1.7 g; Forma: Barra; Grasas: 34 g; Proteínas: 5 g; Sabor: Chocolate; Sal: 0.39 g; Número '
   'del artículo: 2576383',
   '饼干夹心巧克力']),
 ('3004235',
  'name',
  'bambú',
  '竹制',
  ['Almohada de bambú',
   'Vivienda',
   'Accesorios de cama',
   '40x60 cm',
   'Funda de hilo de 30 % bambú y 70 % poliéster, 100 % relleno de fibra hueca de poliéster Syndonfill®\n'
   'Absorbe más humedad que el algodón\n'
   'Ideal para el verano\n'
   'Las fibras naturales de esta almohada de bambú tienen un efecto regulador de la humedad y refrescante que contribuye a un '
   'sueño reparador.',
   'Material: Bambú, Poliéster, Viscosa / rayón; Formato de los cojines: 40x60; Instrucciones de lavado: Lavado a máquina hasta '
   '40 °C; Instrucciones de planchado: Sin planchado; Instrucciones de secado: Apto para secar en un programa de secado regular; '
   'Material de relleno: Poliéster; Rellenable: No; Tipo de cierre: Cierre de cremallera; Tipo de cojines: Cojines en forma '
   'rectangular; Número del artículo: 3004235',
   '竹纤维面料枕头']),
 ('3204597',
  'details',
  'paño',
  '清洁布',
  ['Toallitas para lavadora con protección del color Endless Scent',
   'Hogar',
   'Detergentes y lavavajillas',
   '20 unidades',
   'Aroma fresco\nProtege la ropa de los colores desteñidos',
   'Apto para tipo de aparato: Lavadora; Apto para tipo de colada: Lavado a máquina; Apto para tipo de colada a color: Colada a '
   'color; Cantidad: 20 unidades; Función: Retención del color; Función de limpieza: No; Incluye tapón dosificador: No; '
   'Sustancia: Paño; Tipo de cuidado del color – Colada: PREVENCIÓN DE LA PÉRDIDA DE COLOR; Tipo de dispensador: Paño; Uso '
   'previsto: Lavadora; Número del artículo: 3204597',
   '适用设备类型：洗衣机；适用洗涤类型：机洗；适用彩色衣物类型：彩色衣物；数量：20片；功能：保持衣物颜色；清洁功能：否；含计量盖：否；形态：布片；衣物护色类型：防止褪色；分配器类型：布；预定用途：洗衣机；商品编号：3204597']),
 ('3213297',
  'description',
  'bambú',
  '竹制',
  ['Bóxers Ziki',
   'Moda',
   'Ropa interior',
   'Tallas XL-XXL | 2 uds. | varios colores',
   'Juego de 2 bóxers de diferentes colores\n'
   'De bambú, algodón y elastano\n'
   'Ajuste cómodo y perfecto\n'
   'Unos cómodos calzoncillos bóxer con un ajuste elegante y perfectamente ajustado.',
   'Talla de las prendas de vestir: XL, XXL; Color: Multicolor; Material: Viscosa / rayón, Algodón, Compuesto elastomérico; '
   'Cantidad: 2 unidades; Género: Hombre; Instrucciones de lavado: Lavado a máquina hasta 40 °C; Instrucciones de planchado: '
   'Planchado a temperatura máxima de 110 º C; Instrucciones de secado: No secar en tambor de secado; Tipo de ropa interior / '
   'braga / calzoncillos de bóxer: Shorts tipo bóxer; Número del artículo: 3213297',
   '每套含2条不同颜色的平角内裤，采用竹纤维、棉和氨纶混纺，贴合舒适']),
 ('3223910',
  'name',
  '88',
  'SERIES',
  ['Snacks 88 Seoul Toppokki Chile-lima',
   'Comer y beber',
   'Frutos secos y aperitivos',
   '100 gramos',
   'Sabor picante a chile-lima\n'
   'Crackers de arroz coreanos crujientes\n'
   'Prueba este crujiente aperitivo coreano. Está buenísimo como aperitivo salado.',
   'Carbohidratos: 64.2 g; Consejos sobre conservación: Conservar en un lugar fresco y seco; Contenido: 100 g; De los cuales '
   'azúcares: 13.7 g; De los cuales saturados: 12.3 g; Energía: 496 kcal; Grasas: 26.4 g; Halal: No; Proteínas: 6.1 g; Sabor: '
   'Limón; Sal: 1.6 g; Tipo de patatilla / aperitivo: Patatas fritas a base de arroz; Número del artículo: 3223910',
   '辣椒青柠味年糕零食'])]


def test_context_changes_invalidate_local_term():
    for sku, field, term, expected, values in CASES:
        keys = ('name_es', 'cat1_es', 'cat2_es', 'spec_es', 'desc_es', 'details_es')
        attrs = dict(zip(keys, values))
        attrs['sku'] = sku
        src = SimpleNamespace(**attrs)
        assert _contextual_term(src, field, term, expected, values[-1])
        assert not _contextual_term(src, field, term, expected, values[-1]+'2')
        assert not _contextual_term(src, field, term+'x', expected, values[-1])
        for k in attrs:
            changed = SimpleNamespace(**{**attrs, k: str(attrs[k])+'9'})
            assert not _contextual_term(changed, field, term, expected, values[-1])
