# -*- coding: utf-8 -*-
"""Cognito Managed Login v2 品牌定制(中文登录页配套)。

由 setup.py 的 setup_cognito 调用:
1. ensure_managed_login_version:域升级 ManagedLoginVersion=2(lang=zh-CN 仅在 v2 生效)。
2. ensure_branding:按 SETTINGS 与 branding_assets/ 的 logo 创建或更新品牌样式。

两处均幂等,重复部署安全;settings 固化自 2026-12-03 手工定制并验证的版本
(深藏青顶栏 #0f172a、品牌蓝按钮 #2563eb、浅灰页底 #f1f5f9、浅色模式)。
"""
import base64
import hashlib
import json
from pathlib import Path

ASSETS_DIR = Path(__file__).resolve().parent / "branding_assets"

ASSET_FILES = (
    {"Category": "FORM_LOGO", "ColorMode": "LIGHT", "Extension": "PNG", "File": "logo-icon.png"},
    {"Category": "PAGE_HEADER_LOGO", "ColorMode": "LIGHT", "Extension": "PNG", "File": "logo-horizontal-white.png"},
)

SETTINGS = {'components': {'secondaryButton': {'lightMode': {'hover': {'backgroundColor': 'f2f8fdff',
                                                            'borderColor': '033160ff',
                                                            'textColor': '033160ff'},
                                                  'defaults': {'backgroundColor': 'ffffffff',
                                                               'borderColor': '0972d3ff',
                                                               'textColor': '0972d3ff'},
                                                  'active': {'backgroundColor': 'd3e7f9ff',
                                                             'borderColor': '033160ff',
                                                             'textColor': '033160ff'}},
                                    'darkMode': {'hover': {'backgroundColor': '192534ff',
                                                           'borderColor': '89bdeeff',
                                                           'textColor': '89bdeeff'},
                                                 'defaults': {'backgroundColor': '0f1b2aff',
                                                              'borderColor': '539fe5ff',
                                                              'textColor': '539fe5ff'},
                                                 'active': {'backgroundColor': '354150ff',
                                                            'borderColor': '89bdeeff',
                                                            'textColor': '89bdeeff'}}},
                'form': {'lightMode': {'backgroundColor': 'ffffffff', 'borderColor': 'c6c6cdff'},
                         'borderRadius': 8.0,
                         'backgroundImage': {'enabled': False},
                         'logo': {'location': 'CENTER',
                                  'position': 'TOP',
                                  'enabled': True,
                                  'formInclusion': 'IN'},
                         'darkMode': {'backgroundColor': '0f1b2aff', 'borderColor': '424650ff'}},
                'alert': {'lightMode': {'error': {'backgroundColor': 'fff7f7ff',
                                                  'borderColor': 'd91515ff'}},
                          'borderRadius': 12.0,
                          'darkMode': {'error': {'backgroundColor': '1a0000ff',
                                                 'borderColor': 'eb6f6fff'}}},
                'favicon': {'enabledTypes': ['ICO', 'SVG']},
                'pageBackground': {'image': {'enabled': True},
                                   'lightMode': {'color': 'f1f5f9ff'},
                                   'darkMode': {'color': '0f1b2aff'}},
                'pageText': {'lightMode': {'bodyColor': '414d5cff',
                                           'headingColor': '000716ff',
                                           'descriptionColor': '414d5cff'},
                             'darkMode': {'bodyColor': 'b6bec9ff',
                                          'headingColor': 'd1d5dbff',
                                          'descriptionColor': 'b6bec9ff'}},
                'phoneNumberSelector': {'displayType': 'TEXT'},
                'primaryButton': {'lightMode': {'hover': {'backgroundColor': '1d4ed8ff',
                                                          'textColor': 'ffffffff'},
                                                'defaults': {'backgroundColor': '2563ebff',
                                                             'textColor': 'ffffffff'},
                                                'active': {'backgroundColor': '1e40afff',
                                                           'textColor': 'ffffffff'},
                                                'disabled': {'backgroundColor': 'ffffffff',
                                                             'borderColor': 'ffffffff'}},
                                  'darkMode': {'hover': {'backgroundColor': '89bdeeff',
                                                         'textColor': '000716ff'},
                                               'defaults': {'backgroundColor': '539fe5ff',
                                                            'textColor': '000716ff'},
                                               'active': {'backgroundColor': '539fe5ff',
                                                          'textColor': '000716ff'},
                                               'disabled': {'backgroundColor': 'ffffffff',
                                                            'borderColor': 'ffffffff'}}},
                'pageFooter': {'lightMode': {'borderColor': 'd5dbdbff',
                                             'background': {'color': 'fafafaff'}},
                               'backgroundImage': {'enabled': False},
                               'logo': {'location': 'START', 'enabled': False},
                               'darkMode': {'borderColor': '424650ff',
                                            'background': {'color': '0f141aff'}}},
                'pageHeader': {'lightMode': {'borderColor': '0f172aff',
                                             'background': {'color': '0f172aff'}},
                               'backgroundImage': {'enabled': False},
                               'logo': {'location': 'START', 'enabled': True},
                               'darkMode': {'borderColor': '424650ff',
                                            'background': {'color': '0f141aff'}}},
                'idpButton': {'standard': {'lightMode': {'hover': {'backgroundColor': 'f2f8fdff',
                                                                   'borderColor': '033160ff',
                                                                   'textColor': '033160ff'},
                                                         'defaults': {'backgroundColor': 'ffffffff',
                                                                      'borderColor': '424650ff',
                                                                      'textColor': '424650ff'},
                                                         'active': {'backgroundColor': 'd3e7f9ff',
                                                                    'borderColor': '033160ff',
                                                                    'textColor': '033160ff'}},
                                           'darkMode': {'hover': {'backgroundColor': '192534ff',
                                                                  'borderColor': '89bdeeff',
                                                                  'textColor': '89bdeeff'},
                                                        'defaults': {'backgroundColor': '0f1b2aff',
                                                                     'borderColor': 'c6c6cdff',
                                                                     'textColor': 'c6c6cdff'},
                                                        'active': {'backgroundColor': '354150ff',
                                                                   'borderColor': '89bdeeff',
                                                                   'textColor': '89bdeeff'}}},
                              'custom': {}}},
 'componentClasses': {'dropDown': {'lightMode': {'hover': {'itemBackgroundColor': 'f4f4f4ff',
                                                           'itemBorderColor': '7d8998ff',
                                                           'itemTextColor': '000716ff'},
                                                 'defaults': {'itemBackgroundColor': 'ffffffff'},
                                                 'match': {'itemBackgroundColor': '414d5cff',
                                                           'itemTextColor': '0972d3ff'}},
                                   'borderRadius': 8.0,
                                   'darkMode': {'hover': {'itemBackgroundColor': '081120ff',
                                                          'itemBorderColor': '5f6b7aff',
                                                          'itemTextColor': 'e9ebedff'},
                                                'defaults': {'itemBackgroundColor': '192534ff'},
                                                'match': {'itemBackgroundColor': 'd1d5dbff',
                                                          'itemTextColor': '89bdeeff'}}},
                      'input': {'lightMode': {'defaults': {'backgroundColor': 'ffffffff',
                                                           'borderColor': '7d8998ff'},
                                              'placeholderColor': '5f6b7aff'},
                                'borderRadius': 8.0,
                                'darkMode': {'defaults': {'backgroundColor': '0f1b2aff',
                                                          'borderColor': '5f6b7aff'},
                                             'placeholderColor': '8d99a8ff'}},
                      'inputDescription': {'lightMode': {'textColor': '5f6b7aff'},
                                           'darkMode': {'textColor': '8d99a8ff'}},
                      'buttons': {'borderRadius': 8.0},
                      'optionControls': {'lightMode': {'defaults': {'backgroundColor': 'ffffffff',
                                                                    'borderColor': '7d8998ff'},
                                                       'selected': {'backgroundColor': '0972d3ff',
                                                                    'foregroundColor': 'ffffffff'}},
                                         'darkMode': {'defaults': {'backgroundColor': '0f1b2aff',
                                                                   'borderColor': '7d8998ff'},
                                                      'selected': {'backgroundColor': '539fe5ff',
                                                                   'foregroundColor': '000716ff'}}},
                      'statusIndicator': {'lightMode': {'success': {'backgroundColor': 'f2fcf3ff',
                                                                    'borderColor': '037f0cff',
                                                                    'indicatorColor': '037f0cff'},
                                                        'pending': {'indicatorColor': 'AAAAAAAA'},
                                                        'warning': {'backgroundColor': 'fffce9ff',
                                                                    'borderColor': '8d6605ff',
                                                                    'indicatorColor': '8d6605ff'},
                                                        'error': {'backgroundColor': 'fff7f7ff',
                                                                  'borderColor': 'd91515ff',
                                                                  'indicatorColor': 'd91515ff'}},
                                          'darkMode': {'success': {'backgroundColor': '001a02ff',
                                                                   'borderColor': '29ad32ff',
                                                                   'indicatorColor': '29ad32ff'},
                                                       'pending': {'indicatorColor': 'AAAAAAAA'},
                                                       'warning': {'backgroundColor': '1d1906ff',
                                                                   'borderColor': 'e0ca57ff',
                                                                   'indicatorColor': 'e0ca57ff'},
                                                       'error': {'backgroundColor': '1a0000ff',
                                                                 'borderColor': 'eb6f6fff',
                                                                 'indicatorColor': 'eb6f6fff'}}},
                      'divider': {'lightMode': {'borderColor': 'ebebf0ff'},
                                  'darkMode': {'borderColor': '232b37ff'}},
                      'idpButtons': {'icons': {'enabled': True}},
                      'focusState': {'lightMode': {'borderColor': '0972d3ff'},
                                     'darkMode': {'borderColor': '539fe5ff'}},
                      'inputLabel': {'lightMode': {'textColor': '000716ff'},
                                     'darkMode': {'textColor': 'd1d5dbff'}},
                      'link': {'lightMode': {'hover': {'textColor': '033160ff'},
                                             'defaults': {'textColor': '0972d3ff'}},
                               'darkMode': {'hover': {'textColor': '89bdeeff'},
                                            'defaults': {'textColor': '539fe5ff'}}}},
 'categories': {'form': {'sessionTimerDisplay': 'NONE',
                         'instructions': {'enabled': False},
                         'languageSelector': {'enabled': False},
                         'displayGraphics': True,
                         'location': {'horizontal': 'CENTER', 'vertical': 'CENTER'}},
                'auth': {'federation': {'interfaceStyle': 'BUTTON_LIST', 'order': []},
                         'authMethodOrder': [[{'display': 'BUTTON', 'type': 'FEDERATED'},
                                              {'display': 'INPUT', 'type': 'USERNAME_PASSWORD'}]]},
                'global': {'colorSchemeMode': 'LIGHT',
                           'pageFooter': {'enabled': False},
                           'pageHeader': {'enabled': True},
                           'spacingDensity': 'REGULAR'},
                'signUp': {'acceptanceElements': [{'enforcement': 'NONE', 'textKey': 'en'}]}}}

def _assets_payload() -> list[dict]:
    """读取 logo 文件原始字节,组 API Assets 载荷(惰性读,导入零成本)。

    注意:botocore 的 blob 字段直接收原始字节,不能 base64
    (base64 字符串会被 API 误判为 text/plain 拒绝;CLI file:// 才要 base64)。
    """
    payload = []
    for spec in ASSET_FILES:
        raw = (ASSETS_DIR / spec["File"]).read_bytes()
        payload.append({
            "Category": spec["Category"],
            "ColorMode": spec["ColorMode"],
            "Extension": spec["Extension"],
            "Bytes": raw,
        })
    return payload


def branding_fingerprint() -> str:
    """settings + 资产文件内容的稳定指纹,供部署指纹比对跳过未变化更新。"""
    digest = hashlib.sha256()
    digest.update(json.dumps(SETTINGS, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    for spec in ASSET_FILES:
        digest.update(spec["File"].encode("utf-8"))
        digest.update((ASSETS_DIR / spec["File"]).read_bytes())
    return digest.hexdigest()


def ensure_managed_login_version(cognito, *, user_pool_id: str, domain_prefix: str) -> None:
    """确保托管登录域为 ManagedLoginVersion=2(lang=zh-CN 只在 v2 生效)。"""
    domain = cognito.describe_user_pool_domain(Domain=domain_prefix).get("DomainDescription", {})
    if domain.get("ManagedLoginVersion") == 2:
        print("✓ Cognito domain ManagedLoginVersion=2 已是")
        return
    cognito.update_user_pool_domain(
        UserPoolId=user_pool_id,
        Domain=domain_prefix,
        ManagedLoginVersion=2,
    )
    print(f"✓ Cognito domain 升级 ManagedLoginVersion=2: {domain_prefix}")


def ensure_branding(cognito, *, user_pool_id: str, client_id: str) -> None:
    """创建或更新 Managed Login 品牌样式(幂等,先查后写)。"""
    assets = _assets_payload()
    try:
        existing = cognito.describe_managed_login_branding_by_client(
            UserPoolId=user_pool_id, ClientId=client_id
        ).get("ManagedLoginBranding", {})
    except Exception as exc:
        code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
        if "NotFound" not in code and "NotExist" not in code:
            raise
        existing = {}
    if existing:
        cognito.update_managed_login_branding(
            UserPoolId=user_pool_id,
            ManagedLoginBrandingId=existing["ManagedLoginBrandingId"],
            Settings=SETTINGS,
            Assets=assets,
        )
        print("✓ Managed Login 品牌样式已更新")
    else:
        cognito.create_managed_login_branding(
            UserPoolId=user_pool_id,
            ClientId=client_id,
            Settings=SETTINGS,
            Assets=assets,
        )
        print("✓ Managed Login 品牌样式已创建")
