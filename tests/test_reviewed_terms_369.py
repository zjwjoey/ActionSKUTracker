from types import SimpleNamespace
from action_tracker.localization.qa import _contextual_term

CASES = [('3215621',
  'description',
  'gomas',
  '橡皮筋',
  ['Tabla de cortar de vidrio',
   'Cocina',
   'Menaje de cocina',
   '35x25 cm',
   'De cristal duro superresistente y a prueba de arañazos\n'
   'Con gomas antideslizantes\n'
   'Apto para el lavavajillas\n'
   'Esta tabla de cortar de vidrio es muy práctica. No absorbe olores ni manchas, es fácil de enjuagar y se limpia '
   'rápidamente. ¡Ideal para el uso diario en la cocina!',
   'Color: Transparente; Material: Vidrio; Apto para el lavavajillas: Sí; Forma: Rectangular; Uso doble: No; Número '
   'del artículo: 3215621',
   '这款玻璃砧板采用高强度耐刮玻璃，带防滑胶垫，可用洗碗机清洗。不吸附气味和污渍，易于冲洗，清洁快捷，适合厨房日常使用。']),
 ('3221888',
  'description',
  'goma',
  '橡胶',
  ['Ambientador para el coche Vinove',
   'Bricolaje',
   'Coche',
   '2 unidades | diferentes variantes',
   'Fragancia fresca hasta 60 días\n'
   'Incluye goma elástica y clip para un montaje rápido en las rejillas de ventilación\n'
   'En divertida forma de osito de peluche\n'
   'Aporta un toque de frescura a tu coche con este ambientador con forma de osito.',
   'Apto para tipo de ubicación: Coche; Cantidad: 2 unidades; Concentrado: Sí; Método de fijación: Colgado; Número del '
   'artículo: 3221888',
   '清新香味可持续最长60天；附松紧带和夹子，可快速固定在空调出风口；泰迪熊造型，为车内增添清新气息']),
 ('3200420',
  'description',
  'bambú',
  '竹制',
  ['Pantalones cortos de ciclista de bambú Dolce Bella',
   'Moda',
   'Ropa interior',
   'Tallas S-XL | varios colores',
   'Están hechos de viscosa de bambú suave y transpirable\n'
   'Ideales para llevar debajo de un vestido\n'
   'Estos cómodos pantalones cortos son ideales para los calurosos días de verano bajo un vestido vaporoso.',
   'Talla de las prendas de vestir: XL; Color: Rosa, Negro; Material: Bambú, Poliamida, Compuesto elastomérico; '
   'Altura: de la cintura: Alto; Género: Mujer; Instrucciones de lavado: Lavado a máquina hasta 40 °C; Instrucciones '
   'de planchado: Sin planchado; Instrucciones de secado: No secar en tambor de secado; Prendas de ropa para mujeres '
   'embarazadas: No; Térmico: No; Número del artículo: 3200420',
   '采用柔软透气的竹浆黏胶纤维制成，适合夏季穿在连衣裙内打底']),
 ('2559200',
  'details',
  'Talla de calzado',
  'SHOE_RANGES',
  ['Pantuflas infantiles',
   'Moda',
   'Zapatos',
   'Números 23-34 | diferentes variantes',
   '¡A elegir entre Spidey, Frozen, La Patrulla Canina, Bluey, Stitch y más!\n'
   'Hechas de material supersuave por dentro y por fuera\n'
   'Los pies de los niños se mantendrán calentitos con estas suaves y alegres pantuflas con estampados de sus héroes '
   'favoritos de televisión. Además, no se resbalarán en el salón gracias a la suela antideslizante.',
   'Color: Azul, Púrpura, Diseño, Rojo, Rosa; Material: Poliéster; Calzado abierto o cerrado: Dedos de los pies '
   'cerrados/parte trasera cerrada/entrada abierta; Forma: nariz: Redondo; Género: Unisex; Material: de la plantilla: '
   'Textil; Talla de calzado: 23-25,26-28,29-31,32-34; Tipo de cierre: Deslizante sin elástico; Número del artículo: '
   '2559200',
   '颜色：蓝色、紫色、图案、红色、粉色；材质：聚酯纤维；鞋款开合结构：包头/包后跟/鞋口敞开；鞋头形状：圆形；适用性别：男女通用；鞋垫材质：纺织物；鞋码：23-25、26-28、29-31、32-34；闭合类型：套穿式（无松紧带）；商品编号：2559200']),
 ('2579949',
  'description',
  'paño',
  '清洁布',
  ['Paño anticondensación Valma',
   'Bricolaje',
   'Coche',
   '2 uds.',
   'Mejora la visibilidad\n'
   'Reutilizables\n'
   'Calidad prémium\n'
   'Con este práctico paño anticondensación limpiarás el parabrisas en cuestión de segundos y tendrás una visibilidad '
   'estupenda de los demás conductores.',
   'Color: Azul; Cantidad: 2 unidades; Número del artículo: 2579949',
   '改善视野；可重复使用；品质上乘；使用这款实用的防雾布，只需几秒即可擦拭挡风玻璃，清晰看见其他驾驶者']),
 ('2564066',
  'description',
  'gomas',
  '橡皮筋',
  ['Accesorios navideños para el pelo',
   'Moda',
   'Accesorios para el cabello',
   'Diferentes variantes',
   'Horquilla con lazo de terciopelo, pinzas para el pelo o gomas para el pelo\nFiguras navideñas o purpurina festiva',
   'Color: Marrón, Dorado, Verde, Multicolor, Rojo; Tipo de accesorio para el cabello: Goma para cola de caballo, '
   'Horquilla, Clip para el cabello; Número del artículo: 2564066',
   '天鹅绒蝴蝶结发卡、发夹或发圈；圣诞造型或节日闪粉装饰']),
 ('3216195',
  'description',
  'iluminación',
  '照明灯',
  ['Vela LED',
   'Vivienda',
   'Decoración',
   'Ø 7,5x15 cm | varios colores',
   'Vela con luz led cálida\n'
   'Relieve acanalado\n'
   'Con temporizador: 6 horas encendido y 18 horas apagado\n'
   'Con esta vela led disfrutarás de una iluminación acogedora durante más tiempo. Se enciende y apaga fácilmente con '
   'un interruptor, para que no tengas que preocuparte por el riesgo de incendio.',
   'Color: Marrón, Rojo; Con interruptor de encendido y apagado: Sí; Código de batería: AA; Incluye fuente de luz: Sí; '
   'Modelo: Rayas; Número de pilas necesarias: 2; Pilas incluidas: No; Tipo de alimentación: Batería; Tipo de vela: '
   'Vela LED; Número del artículo: 3216195',
   '暖光LED蜡烛\n带棱纹浮雕\n定时功能：亮6小时，灭18小时\n有了这款LED蜡烛，您就能更长时间享受温馨的灯光。只需轻轻一按开关即可轻松启闭，让您无需担心火灾隐患。']),
 ('3225710',
  'name',
  'XSHOT',
  'Turbo Fire',
  ['Turbo Fire Dartblaster Zuru XSHOT',
   'Juguetes',
   'Juguetes de exterior',
   '49 piezas',
   'Lanza hasta 48 dardos consecutivos\n'
   'Alcance de hasta unos 27 metros\n'
   'Incluye dardos\n'
   '¡Vive la acción con el lanzador de dardos XSHOT Turbo Fire! Este potente bláster dispara hasta 48 dardos '
   'consecutivos en un abrir y cerrar de ojos, perfecto para batallas emocionantes.',
   'Color: Rojo; Edad adecuada: A partir de 8 años; Número del artículo: 3225710',
   'Turbo Fire飞镖发射器'])]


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
