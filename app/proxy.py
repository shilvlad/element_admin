import ipaddress


class TrustedProxyMiddleware:
    def __init__(self,app,trusted):
        self.app=app
        self.networks=[ipaddress.ip_network(value.strip(),strict=False) for value in trusted.split(',') if value.strip()]

    def trusted(self,value):
        try: return any(ipaddress.ip_address(value) in network for network in self.networks)
        except ValueError: return False

    async def __call__(self,scope,receive,send):
        if scope['type']=='http' and scope.get('client') and self.trusted(scope['client'][0]):
            headers=dict(scope['headers'])
            forwarded=headers.get(b'x-forwarded-for',b'').decode('ascii',errors='ignore')
            try:
                addresses=[str(ipaddress.ip_address(a.strip())) for a in forwarded.split(',') if a.strip()]
                if addresses:
                    client=next((a for a in reversed(addresses) if not self.trusted(a)),addresses[0])
                    scope=dict(scope,client=(client,0))
                protocol=headers.get(b'x-forwarded-proto',b'').decode('ascii',errors='ignore').strip()
                if protocol in ('https','http'): scope=dict(scope,scheme=protocol)
            except ValueError: pass
        await self.app(scope,receive,send)
