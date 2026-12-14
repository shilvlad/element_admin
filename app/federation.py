import http.client
import json
import re
import socket
import ssl
from urllib.parse import urlsplit

from .config import settings

SERVER_NAME = re.compile(r"([a-z0-9-]+(?:\.[a-z0-9-]+)*)(?::([0-9]{1,5}))?", re.IGNORECASE)


def server_address(value):
    match = SERVER_NAME.fullmatch(value) if isinstance(value, str) else None
    if not match or len(match[1]) > 253:
        raise ValueError("Недопустимое имя Matrix-сервера")
    port = int(match[2]) if match[2] else None
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("Недопустимый порт Matrix-сервера")
    return match[1].lower(), port


def https_json(host, port, path):
    connection = http.client.HTTPSConnection(host, port, timeout=5)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        if response.status != 200:
            return response.status, None
        body = response.read(16385)
        if len(body) > 16384:
            raise ValueError("Слишком большой ответ")
        return response.status, json.loads(body)
    finally:
        connection.close()


def federation_checks():
    results = []
    stage = "Имя сервера"
    try:
        host, port = server_address(settings.matrix_server_name)
        homeserver = urlsplit(settings.matrix_homeserver)
        configured_ports = {(host, port)} if port else set()
        if homeserver.port:
            configured_ports.add((homeserver.hostname, homeserver.port))

        stage = ".well-known"
        if port is None:
            code, data = https_json(host, 443, "/.well-known/matrix/server")
            if code == 404:
                results.append((stage, "Нет записи. Проверяется порт 8448 напрямую, без SRV."))
            elif code != 200:
                results.append((stage, f"HTTP {code}. Проверка делегирования не завершена."))
                return results
            else:
                if not isinstance(data, dict):
                    raise ValueError("Некорректный ответ")
                host, port = server_address(data.get("m.server"))
                target = f"{host}:{port}" if port else host
                results.append((stage, target if port else f"{target} · проверяется порт 8448 без SRV"))
        else:
            results.append((stage, "В имени сервера задан порт. Делегирование пропущено."))

        stage = "Federation API"
        port = port or 8448
        if host not in {server_address(settings.matrix_server_name)[0], homeserver.hostname} or (
            port not in {443, 8448} and (host, port) not in configured_ports
        ):
            results.append((stage, "Делегат вне настроенных адресов панели. HTTPS-запрос не выполнялся."))
            return results
        results.append(("Адрес проверки", f"{host}:{port}"))
        code, data = https_json(host, port, "/_matrix/federation/v1/version")
        if code != 200:
            results.append((stage, f"TLS OK · HTTP {code}"))
        else:
            server = data.get("server") if isinstance(data, dict) else None
            if not isinstance(server, dict) or not all(
                isinstance(server.get(key), str) and server[key] for key in ("name", "version")
            ):
                raise ValueError("Некорректный ответ")
            results.append((stage, f"TLS OK · {server['name']} {server['version']}"))
    except ssl.SSLError:
        results.append((stage, "Ошибка проверки TLS"))
    except socket.gaierror:
        results.append((stage, "Ошибка разрешения DNS"))
    except TimeoutError:
        results.append((stage, "Истекло время ожидания"))
    except (OSError, http.client.HTTPException):
        results.append((stage, "Не удалось получить ответ по HTTPS"))
    except ValueError:
        results.append((stage, "Некорректное имя сервера или формат ответа"))
    return results
