"""Public failure metadata without exception strings or upstream response bodies."""
def safe_error(exc):
    status=getattr(exc,'status_code',None)
    if not isinstance(status,int): status=getattr(getattr(exc,'response',None),'status_code',None)
    if isinstance(status,int) and 100<=status<=599: return f'Проверка не выполнена: HTTP {status}.'
    return 'Проверка не выполнена. Проверьте доступность сервиса и настройки.'
