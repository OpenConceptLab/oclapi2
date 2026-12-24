from rest_framework.exceptions import ParseError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser


class JSONObjectParser(JSONParser):
    """JSON whose body is an object, as views read fields from it. Any other JSON is a 400."""
    def parse(self, stream, media_type=None, parser_context=None):
        data = super().parse(stream, media_type=media_type, parser_context=parser_context)
        if not isinstance(data, dict):
            raise ParseError('Send a JSON object.')
        return data


# for a view whose body can be a list or a single value
ANY_JSON_PARSER_CLASSES = (JSONParser, FormParser, MultiPartParser)
