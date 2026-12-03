import os
from pathlib import Path
from playwright.sync_api import sync_playwright

output=Path('ui-results');output.mkdir(exist_ok=True)
base=os.environ.get('UI_BASE_URL','http://127.0.0.1:8765')
with sync_playwright() as p:
    browser=p.chromium.launch()
    for width,height,name in [(1440,1000,'desktop'),(390,844,'mobile')]:
        page=browser.new_page(viewport=dict(width=width,height=height),is_mobile=name=='mobile',has_touch=name=='mobile')
        page.goto(base+'/login')
        page.locator('input[name=username]').fill(os.environ.get('UI_ADMIN_USERNAME','ci-test-admin'))
        page.locator('input[name=password]').fill(os.environ.get('UI_ADMIN_PASSWORD','ci-password8'))
        page.get_by_role('button',name='Войти',exact=True).click()
        page.wait_for_url(base+'/')
        for path in ['/','/requests','/users','/rooms','/diagnostics','/settings','/admins','/backups','/deliveries','/request']:
            page.goto(base+path)
            assert page.locator('h1').count()>0,path
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth+1'),f'{name}: overflow {path}'
            if path=='/diagnostics' and not os.environ.get('UI_BASE_URL'):
                cards=page.locator('.metrics-grid > article')
                assert cards.count()==4
                boxes=[cards.nth(i).bounding_box() for i in range(4)]
                if name=='desktop':
                    assert boxes[0]['y']==boxes[1]['y'] and boxes[2]['y']==boxes[3]['y']
                    assert boxes[0]['x']==boxes[2]['x'] and boxes[1]['x']==boxes[3]['x']
                else: assert all(box['x']==boxes[0]['x'] for box in boxes)
            if path=='/users':
                page.locator('.user-actions summary').first.click()
                assert page.get_by_role('button',name='Сбросить пароль по ссылке',exact=True).is_visible()
            page.screenshot(path=str(output/(name+'-'+(path.strip('/') or 'home')+'.png')),full_page=True)
        page.close()
    browser.close()
