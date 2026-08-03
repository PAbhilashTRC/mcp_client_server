from __future__ import annotations
import time
from typing import Any
import httpx
from app.config import Settings

class EsriClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._service_definition: dict[str, Any] | None = None
        self._layer_cache: dict[int, dict[str, Any]] = {}
        self._portal_token: str | None = None
        self._portal_token_expires_at: float = 0

    def _get_http_client(self) -> httpx.Client:
        return httpx.Client(timeout=self.settings.query_timeout_seconds)

    def _request_json(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._get_http_client() as client:
            response = client.get(url, params=params)
            response.raise_for_status()
            payload = response.json()
        return payload

    def _inject_token(self, params: dict[str, Any]) -> dict[str, Any]:
        output = dict(params)
        token = self.get_portal_token()
        if token:
            output["token"] = token
        return output

    def get_portal_token(self) -> str | None:
        if not self.settings.portal_token_enabled:
            return None

        if self._portal_token and time.time() < self._portal_token_expires_at:
            return self._portal_token

        token_url = f"{self.settings.esri_portal_url}/sharing/rest/generateToken"
        params = {
            "username": self.settings.esri_portal_username,
            "password": self.settings.esri_portal_password,
            "client": "referer",
            "referer": self.settings.esri_portal_referer,
            "expiration": self.settings.esri_portal_token_expiration,
            "f": "json",
        }

        with self._get_http_client() as client:
            response = client.post(token_url, data=params)
            response.raise_for_status()
            payload = response.json()

        token = payload.get("token", "")
        if not token:
            details = payload.get("error", payload)
            raise RuntimeError(f"Failed to generate ESRI portal token: {details}")

        self._portal_token = token
        self._portal_token_expires_at = time.time() + 55 * 60
        return token

    def get_service_definition(self) -> dict[str, Any]:
        if self._service_definition is None:
            params = self._inject_token({"f": "pjson"})
            self._service_definition = self._request_json(
                self.settings.esri_feature_server_url,
                params=params,
            )
        return self._service_definition

    def get_service_layers(self) -> dict[str, Any]:
        """
        Return the available ESRI service layers and tables so the model can choose the correct layer.        
        """
        payload = self.get_service_definition()
        layers = [
            {
                "id": layer.get("id"),
                "name": layer.get("name"),
                "type": layer.get("type"),
                "geometryType": layer.get("geometryType"),
            }
            for layer in payload.get("layers", [])
        ]
        tables = [
            {
                "id": table.get("id"),
                "name": table.get("name"),
                "type": table.get("type"),
            }
            for table in payload.get("tables", [])
        ]
        return {"layers": layers, "tables": tables}

    def get_layer_schema(self, layer_id: int) -> dict[str, Any]:
        """
        Return the schema for a layer including field names and geometry type.
        Args:
            layerId: The numeric ESRI layer id.
        """
        if layer_id not in self._layer_cache:
            url = f"{self.settings.esri_feature_server_url}/{layer_id}"
            params = self._inject_token({"f": "pjson"})
            self._layer_cache[layer_id] = self._request_json(url, params=params)

        layer = self._layer_cache[layer_id]
        return {
            "id": layer.get("id"),
            "name": layer.get("name"),
            "type": layer.get("type"),
            "geometryType": layer.get("geometryType"),
            "displayField": layer.get("displayField"),
            "objectIdField": layer.get("objectIdField"),
            "typeIdField": layer.get("typeIdField"),
            "types": [
                {
                    "id": item.get("id"),
                    "name": item.get("name"),
                }
                for item in layer.get("types", [])
            ],
            "fields": [
                {
                    "name": field.get("name"),
                    "alias": field.get("alias"),
                    "type": field.get("type"),
                    "has_domain": bool(field.get("domain")),
                }
                for field in layer.get("fields", [])
            ],
        }

    def get_field_domain(self, layer_id: int, field_name: str) -> dict[str, Any]:
        """
        Return coded value domain details for a specific field on a layer.
        Args:
            layer_id: The numeric ESRI layer id.
            field_name: The exact field name to inspect.
        """
        if layer_id not in self._layer_cache:
            self.get_layer_schema(layer_id)

        layer = self._layer_cache[layer_id]
        fields = layer.get("fields", [])
        field = next((item for item in fields if item.get("name") == field_name), None)
        if not field:
            raise ValueError(f"Field '{field_name}' was not found on layer {layer_id}")

        domain = field.get("domain")
        if not domain:
            return {
                "layer_id": layer_id,
                "layer_name": layer.get("name"),
                "field_name": field_name,
                "domain": None,
            }

        if domain.get("type") == "codedValue":
            coded_values = [
                {"name": item.get("name"), "code": item.get("code")}
                for item in domain.get("codedValues", [])
            ]
            return {
                "layer_id": layer_id,
                "layer_name": layer.get("name"),
                "field_name": field_name,
                "domain_type": "codedValue",
                "coded_values": coded_values,
            }

        return {
            "layer_id": layer_id,
            "layer_name": layer.get("name"),
            "field_name": field_name,
            "domain_type": domain.get("type"),
            "domain": domain,
        }

    def geocode_address(self, address: str) -> dict[str, Any]:
        """
        Use the configured ESRI geocoder to convert an address into coordinates.
                        - Extract the street address from the question and return it in in the format '123 Main St, Naperville, IL'
                        - Look for common street suffixes like 'St', 'Ave', 'Blvd', 'Dr', 'Ct', 'Ln', 'Rd', 'Pkwy', 'Pl', 'Ter', 'Way', 'Cir', 'Hwy', 'Trl', 'Xing', 'Pass', 'Loop'.
                        - All street addresses will be in Naperville, IL.
        Args: 
            address: The address to geocode
        """
        params = {
            "SingleLine": address,
            "outFields": "Match_addr,Addr_type",
            "maxLocations": 1,
            "f": "pjson",
        }
        payload = self._request_json(self.settings.esri_geocode_url, params=params)
        candidates = payload.get("candidates", [])
        if not candidates:
            raise ValueError(f"No geocode candidate was found for '{address}'")

        candidate = candidates[0]
        location = candidate.get("location", {})
        return {
            "address": candidate.get("address"),
            "score": candidate.get("score"),
            "location": {
                "x": location.get("y"),
                "y": location.get("x"),
                "spatialReference": location.get("spatialReference", {"wkid": 4326}),
            },
        }

    def run_query(self, url_path: str, params: dict[str, Any]) -> dict[str, Any]:
        relative_path = url_path if url_path.startswith("/") else f"/{url_path}"
        endpoint = f"{self.settings.esri_feature_server_url}{relative_path}"
        normalized_params = self._inject_token(dict(params))
        normalized_params.setdefault("f", "json")
        return self._request_json(endpoint, params=normalized_params)
