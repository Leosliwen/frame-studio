"""Explicit, opt-in multi-view plans. The user's original prompt stays intact."""
import io
from PIL import Image


def character_layout_problem(data):
    """Conservative guard for separated figures on a plain studio background.

    This is a layout check, not a general person detector. Unknown backgrounds
    pass through; clear multi-column figures are kept but cannot become anchors.
    """
    with Image.open(io.BytesIO(data)) as image:
        image=image.convert('RGB'); image.thumbnail((256,256))
        w,h=image.size; pixels=image.load()
        corners=[pixels[x,y] for x,y in ((0,0),(w-1,0),(0,h-1),(w-1,h-1))]
        if max(max(p[c] for p in corners)-min(p[c] for p in corners) for c in range(3))>24:return None
        bg=tuple(sum(p[c] for p in corners)/4 for c in range(3))
        mask=[[max(abs(pixels[x,y][c]-bg[c]) for c in range(3))>24 for y in range(h)] for x in range(w)]
        occupied=[sum(column)>=h*.10 for column in mask]
        # Close tiny gaps within a face/clothing, without joining separate bodies.
        for x in range(1,w-1):
            if occupied[x-1] and occupied[x+1]:occupied[x]=True
        runs=[];start=None
        for x,active in enumerate(occupied+[False]):
            if active and start is None:start=x
            if not active and start is not None:
                if x-start>=w*.065:
                    ys=[y for y in range(h) if any(mask[k][y] for k in range(start,x))]
                    if ys and max(ys)-min(ys)>=h*.5:runs.append((start,x))
                start=None
        if len(runs)>=2:return f'发现{len(runs)}个明显分离的竖向主体，疑似多人排版'
    return None

VIEWS = {
    'character': [('front', '正面'), ('side', '侧面'), ('back', '背面')],
    'scene': [('south_north', '南朝北'), ('north_south', '北朝南')],
}


def view_prompt(kind, prompt, settings, view):
    if kind=='scene' and isinstance(settings.get('scene_brief'),str) and settings['scene_brief'].strip():prompt=settings['scene_brief']
    prefix = prompt + '\n\n【当前这张图片的拍摄要求】\n'
    if kind == 'character':
        common = ('一张人物照片，整幅画面中仅有一个人、一具完整身体、一个头。人物独自站在画面中央，身体两侧留空，背景简洁。'
                  '完整保留用户描述的身份、年龄、脸型、肤色、发型、服装、配饰、身形比例和画风。'
                  '若原文指定景别则遵循原文，否则从头顶到鞋底完整入镜。只显示当前镜头角度可见的身体细节，服装图案与配饰保持在人体的实际位置。')
        direction = {
            'front': '本次唯一的拍摄角度是正面。人物的脸、胸口、双膝和脚尖都正对镜头，左右肩对称可见。画面只呈现这个独自站立的人。',
            'side': '以第一张参考图中的人物为唯一身份和服装依据，保持其五官、发型、衣服、配饰、身材、背景与光线。重新拍摄这个人：本次唯一的角度是严格90度侧面，脸朝画面左边，头、肩、胸、髋部与脚尖一起侧向左边。镜头只看到一个人的侧面轮廓。参考图只提供外观依据，输出是一幅独立的新照片。',
            'back': (
                '以第一张参考图中的人物为唯一身份和服装依据，保持其发型、衣服、配饰、身材与极简光滑纯色影棚背景光线。'
                '重新拍摄这个人：将人物旋转为严格180度纯背面，完整后脑勺、平顺闭合的衣服后背、缠绕腰带后侧、自然下垂的手肘后侧与手背、腿部后侧与双靴后跟正对镜头，脚尖与视线朝向远离镜头的方向。'
                '参考图只提供外观依据，输出是一幅背景极其干净光滑的独立新照片，画面只呈现这个人的完整背影。'
            ),
        }[view]
        effective_common = common.replace('脸型、', '') if view == 'back' else common
        return prefix + direction + '\n' + effective_common + '\n本次画布中只有上述一个人。'
    walls = settings.get('scene_walls', {})
    # The four-wall specification stays in the saved settings. Only the three
    # visible walls go into this image request; describing furniture behind the
    # camera makes models move it into view or produce a two-panel composite.
    visible = ([('north','正前方北墙'),('west','画面左侧西墙'),('east','画面右侧东墙')] if view=='south_north' else
               [('south','正前方南墙'),('east','画面左侧东墙'),('west','画面右侧西墙')])
    layout = '\n'.join(f'{label}：{walls.get(key, "")}' for key, label in visible)
    scope = '本次只输出一张单幅照片，整张画布只有一个视点。严禁上下分屏、左右分屏、多格、对比图、拼图、剖面图、文字、方向字样或水印。'
    common = ('这是一个固定的三维空间。四面按真实世界方位固定；门窗、墙面材质、纹理、家具、灯具、地板、天花板、建筑尺寸与物件坐标保持一致。'
              '东西两面的共享部分必须对应，未重合部分沿同一墙面自然连续，纹理、踢脚线、窗列与家具边缘不突然改变。'
              '维持相同镜头焦段、镜头高度、天气、时段和世界光源方向；反向观察时允许正确透视变化，不可镜像复制或移动物体。'
              + ('南墙完全在相机背后，不能出现在画面中，不得把南墙的物件搬到侧墙。东西墙的北端在画面远处，南端在画面近处。' if view=='south_north' else
                 '北墙完全在相机背后，不能出现在画面中，不得把北墙的物件搬到侧墙。东西墙的北端在画面近处，南端在画面远处。参考图中同一侧墙沿墙物件的远近顺序在当前反打中必须反转。'))
    direction = ('基准视图：相机在空间南侧朝北看，广角同时看到北面正对镜头、西面在画面左侧、东面在画面右侧。' if view == 'south_north' else
                 '第一张参考图是同一空间的南朝北基准视图。相机移到北侧朝南看，广角同时看到南面正对镜头、东面在画面左侧、西面在画面右侧。根据四面描述构建正确反打视角，不要复制基准图或照镜子。保持东西墙的物件沿墙坐标和连续关系。')
    return prefix + scope + '\n' + direction + '\n【取自场景四面描述的当前可见三面】\n' + layout + '\n' + common + '\n' + scope


def plan_views(item, request, baseline):
    kind = item['kind']; settings = item['settings']
    if not settings.get('multi_view') or kind not in VIEWS:
        if request.get('view'): raise ValueError('请先启用多视角生成')
        return None
    if kind == 'scene':
        walls = settings.get('scene_walls', {})
        if not isinstance(walls, dict) or any(not isinstance(walls.get(k), str) or not walls[k].strip() for k in ('north','east','south','west')):
            raise ValueError('请填写场景东、南、西、北四面的描述')
        if any(len(walls[k]) > 12000 for k in ('north','east','south','west')): raise ValueError('每面描述最多12000字')
    names = dict(VIEWS[kind]); first = VIEWS[kind][0][0]
    view = request.get('view')
    if view and view not in names: raise ValueError('视角不正确')
    if view and view != first and not baseline: raise ValueError('请先生成或选择本角色/场景的基准图')
    chosen = [(view, names[view])] if view else VIEWS[kind]
    return {'kind':kind, 'baseline':baseline['id'] if baseline else None,
            'steps':[{'view':v, 'label':label, 'prompt':view_prompt(kind,item['prompt'],settings,v)} for v,label in chosen]}
