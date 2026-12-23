"""
The engine's messages: OCL's own wording for each thing it reports, keyed by the message ids the HL7 Terminology
Ecosystem IG's test cases use (the operationoutcome-message-id extension, which clients filter on).

- The IG fixes a message's severity, its issue type and the facts it names, not its words (requirements.md, "Issues
  and Messages"): its expected responses ask for fragments (the code, the code system, the versions...), matched
  ignoring case. Each text here names them. The few the IG gives word for word are those words.
- A key in lower case is a message the IG gives no id for: it is reported without one.
- Values are named; a list reads as a comma-separated list.

text(key, **values) writes one; issue(severity, issue_code, tx_type, key, **values) makes the Issue that carries it
(expression, http_status and extra are the Issue's; every other keyword is a value).
Each operation's messages are in a section of their own below.
"""
import string
from collections import namedtuple

from core.fhir.engine.outcome import Issue


class Message(namedtuple('Message', 'template message_id')):
    @property
    def fields(self):
        return {name for _, name, _, _ in string.Formatter().parse(self.template) if name}


def define(**templates):
    """Messages under their keys: a key in lower case has no message id."""
    return {key: Message(template, None if key.islower() else key) for key, template in templates.items()}


MESSAGES = {
    # --- code systems and codes ---
    **define(
        UNKNOWN_CODESYSTEM="The code system '{system}' is unknown",
        UNKNOWN_CODESYSTEM_CODING_NOT_CHECKED="The code system '{system}' is unknown, so this coding was not checked",
        UNKNOWN_CODESYSTEM_VERSION="Version '{version}' of the code system '{system}' is unknown. The versions known "
                                   "are {known}",
        UNKNOWN_CODESYSTEM_VERSION_EXP="The value set uses version '{version}' of the code system '{system}', which is "
                                       "unknown. The versions known are {known}",
        UNKNOWN_CODESYSTEM_VERSION_NONE="Version '{version}' of the code system '{system}' is unknown: no version of "
                                        "that code system is known",
        # each begins "Unknown code", so it sorts after None_of_the_provided_codes_are_in_the_value_set_one where the
        # IG's expected files put it (the runner orders issues that otherwise tie by their text)
        Unknown_Code_in="Unknown code '{code}': it is not in the code system '{system}'",
        Unknown_Code_in_Version="Unknown code '{code}': it is not in the code system '{system}' version '{version}'",
        UNKNOWN_CODE_IN_FRAGMENT="The code '{code}' was not found in the code system '{system}' version '{version}', "
                                 "but that code system is a fragment, so the code may still be valid",
        CODE_CASE_DIFFERENCE="The code '{code}' differs from the code '{correct}' only in case, which is accepted: "
                             "the code system '{system}' version '{version}' is case-insensitive",
        code_system_not_present="The code system '{system}' version '{version}' cannot be used to expand or "
                                "validate: its content is {content}",
        CODESYSTEM_CS_NO_SUPPLEMENT="'{canonical}' is a code system supplement, not a code system: codes are not "
                                    "validated against a supplement",
        VALUESET_SUPPLEMENT_MISSING="Required supplement not found: {supplement}",
        supplement_not_supported="The supplement '{supplement}' of the code system '{system}' would be used here, "
                                 "where this server doesn't support code system supplements yet: send the request "
                                 "without it",
        MSG_DEPRECATED="The {resource} {canonical} is deprecated",
        MSG_DRAFT_SRC_STATUS="The {resource} {canonical} is a draft",
        MSG_EXPERIMENTAL="The {resource} {canonical} is experimental",
        MSG_WITHDRAWN="The {resource} {canonical} is withdrawn",
    ),
    # --- concepts: status and selectability ---
    **define(
        INACTIVE_CONCEPT_FOUND="The concept '{code}' has the status {status}: it is not active",
        DEPRECATED_CONCEPT_FOUND="The concept '{code}' has the status {status}: it is valid, but its use is "
                                 "discouraged",
        STATUS_CODE_WARNING_CODE="The code '{code}' is not active, so it is not valid here",
        ABSTRACT_CODE_NOT_ALLOWED="The code '{system}#{code}' is abstract (not selectable), and this validation does "
                                  "not accept abstract codes",
        CONCEPT_DEPRECATED_IN_VALUESET="The presence of the concept '{code}' in the system '{system}' in the value set "
                                       "{value_set} is marked with a status of {status} and its use should be reviewed",
    ),
    # --- displays and languages ---
    **define(
        Display_Name_for__should_be_one_of__instead_of="The display '{display}' is not a display of "
                                                       "'{system}#{code}' in the languages {languages}: the valid "
                                                       "ones are {valid}",
        Display_Name_WS_for__should_be_one_of__instead_of="The display '{display}' of '{system}#{code}' differs from "
                                                          "a valid one only in its spaces: the valid ones are {valid}",
        NO_VALID_DISPLAY_FOUND_NONE_FOR_LANG_ERR="'{system}#{code}' has no display in the languages {languages}, "
                                                 "and '{display}' is not one of its other displays ({valid})",
        NO_VALID_DISPLAY_FOUND_NONE_FOR_LANG_OK="'{system}#{code}' has no display in the languages {languages}; "
                                                "'{display}', one of its displays in another language, is accepted",
        INACTIVE_DISPLAY_FOUND="'{display}' is no longer considered a correct display for code '{code}' "
                               "(status = {status}). The correct display is '{correct}'",
        INVALID_DISPLAY_NAME="Invalid displayLanguage: '{value}'",
    ),
    # --- codings ---
    **define(
        Coding_has_no_system__cannot_validate="The coding has no system, so its code cannot be validated",
        Coding_has_no_system_or_code__cannot_validate="The coding has neither a system nor a code, so it cannot be "
                                                      "validated",
        Terminology_TX_System_Relative="A coding's system must be an absolute URI, not a local reference",
        Terminology_TX_System_ValueSet2="The system '{system}' is a value set, not a code system",
        Coding_has_no_code="The coding has no code",
        no_code_to_validate="Unable to find code to validate (looked for coding | codeableConcept | code+system | "
                            "code+inferSystem in parameters",
    ),
    # --- value sets ---
    **define(
        Unable_to_resolve_value_Set_="The value set '{value_set}' could not be found",
        VS_EXP_IMPORT_UNK_PINNED="Version '{version}' of the value set '{value_set}', which default-valueset-version "
                                 "names, could not be found",
        VALUESET_CIRCULAR_REFERENCE="The value set '{value_set}' imports itself, directly or through other value sets",
        VALUESET_MODIFIER_EXTENSION_UNKNOWN="The value set uses the modifier extension '{url}', which this server "
                                            "does not understand",
        UNABLE_TO_HANDLE_SYSTEM_FILTER_WITH_NO_VALUE="The filter '{property} {op}' on the code system '{system}' has "
                                                     "no value",
        codes_need_system="{part} lists codes or filters but names no code system to take them from",
        compose_invalid="The value set's definition can't be used as written: {error}",
        filter_not_supported="The filter '{property} {op} {value}' on the code system '{system}' is not "
                             "supported",
        filter_invalid="The filter '{property} {op} {value}' on the code system '{system}' cannot be applied: "
                       "{error}",
        hierarchy_too_costly="The concepts under '{code}' in the code system '{system}' are more than {limit}, too "
                             "many to walk",
        filter_too_costly="The filters {filters} would search {count} concepts of the code system '{system}', more "
                          "than {limit} in one request: narrow the include with codes or a hierarchy filter",
        VALUESET_TOO_COSTLY="The value set '{value_set}' has more than {limit} codes, too many to expand",
        None_of_the_provided_codes_are_in_the_value_set_one="The code '{system}#{code}' is not in the value set "
                                                            "'{value_set}'",
        TX_GENERAL_CC_ERROR_MESSAGE="None of the codings of the CodeableConcept is in the value set '{value_set}'",
        UNABLE_TO_INFER_CODESYSTEM="The code system of the code '{code}' cannot be inferred: the value set "
                                   "'{value_set}' does not contain it",
        UNABLE_TO_INFER_CODESYSTEM_UNKNOWN_SYSTEM="The code system of the code cannot be inferred: the value set "
                                                  "includes the code system '{system}', which is unknown",
        Unable_to_resolve_system__value_set_has_multiple_matches="The code system of the code '{code}' cannot be "
                                                                 "inferred: the value set '{value_set}' has it in "
                                                                 "more than one code system ({systems})",
    ),
    # --- the request ---
    **define(
        too_slow="The operation took too long to process and was stopped.",
    ),
    # --- versions ---
    **define(
        VALUESET_VALUE_MISMATCH="The coding's version '{version}' of the code system '{system}' is not version "
                                "'{used}', which the value set uses",
        VALUESET_VALUE_MISMATCH_DEFAULT="The coding's version '{version}' of the code system '{system}' is not the "
                                        "default version '{used}'",
        VALUESET_VALUE_MISMATCH_CHANGED="The coding's version '{version}' of the code system '{system}' is not "
                                        "version '{used}', which the version parameter '{rule}' requires",
        VALUESET_VERSION_CHECK="Version '{version}' of the code system '{system}' is used, but check-system-version "
                               "asks for '{check}'",
        OCL_VS_EXP_VERSION_CHECK="Version '{version}' of the code system '{system}' is used, but the parameters of a "
                                 "value set it imports ask for another version",
    ),
    # --- $validate-code ---
    **define(
        coding_not_of_code_system="The coding's system '{system}' is not the code system '{url}' this validates "
                                  "against",
        coding_version_not_of_code_system="The coding's version '{version}' is not version '{used}' of the code "
                                          "system '{system}' this validates against",
        codings_not_codings="Each of {name}'s codings must be a Coding",
        coding_not_coding="{name} must be a Coding, its system, version, code and display text",
    ),
    # --- $expand, $lookup, $subsumes and $translate ---
    **define(
        lookup_no_code="$lookup needs the code to look up: code and system, or coding",
        lookup_no_system="$lookup needs the code system the code is from: system, or the coding's system",
        lookup_language_none="The code system '{system}' has no display in the language '{language}': the display "
                             "is in its own language",
        expand_no_value_set="$expand needs the value set to expand: url, or valueSet",
        expand_unclosed_fragment="The expansion is incomplete: the code system {systems} is a fragment, so it "
                                 "has codes this server doesn't know",
        expand_no_definition="The value set '{value_set}' has an expansion but no definition (compose): an "
                             "expansion is made from a definition, and one given without it isn't reused",
        expand_unclosed="The expansion is incomplete: it includes codes that can't all be listed",
        expand_unclosed_reserved="The expansion is incomplete: the code system {systems} reserves code spaces for "
                                 "codes its users define, which are members but can't all be listed",
        subsumes_content="The code system '{system}' has content '{content}', so it doesn't hold the concepts "
                         "$subsumes compares",
        translate_no_concept="$translate needs the concept to translate: sourceCode and sourceSystem, sourceCoding "
                             "or sourceCodeableConcept (in R4: code and system, coding or codeableConcept)",
        translate_more="Only the first {limit} matches are listed.",
        translate_no_map="No ConceptMap that applies translates '{concept}'",
        translate_no_map_to="No ConceptMap that applies translates '{concept}' into '{target}'",
        translate_map_not_found="The ConceptMap '{concept_map}' could not be found",
        translate_other_map_not_found="The ConceptMap '{other_map}', to which '{concept_map}' passes the codes it "
                                      "doesn't map, could not be found",
        translate_delegation_too_long="The ConceptMaps pass a code on (unmapped other-map) more than {limit} times "
                                      "from '{concept_map}': the chain is circular, or too long",
        translate_value_set_in_map="The ConceptMap '{concept_map}' names a value set in place of a code at {path}, "
                                   "which $translate does not support",
        translate_target_system_unknown="The code system '{system}' is not known, so the target code '{code}' has "
                                        "not been checked",
        translate_conditional_target="The ConceptMap '{concept_map}' maps to '{code}' only under conditions "
                                     "(dependsOn), which $translate does not evaluate",
        translate_target_code_invalid="The target code '{code}' is not a code of the code system '{system}'",
    ),
}


def rendered(value):
    """A value as a message writes it: a list (or tuple) as a comma-separated list."""
    if isinstance(value, (list, tuple)):
        return ', '.join(str(item) for item in value)
    return value


def text(key, **values):
    """The message `key` with its values. A missing value is a KeyError (a defect, never the caller's)."""
    message = MESSAGES[key]
    missing = message.fields - set(values)
    if missing:
        raise KeyError(f'{key} needs {", ".join(sorted(missing))}')
    return message.template.format(**{name: rendered(value) for name, value in values.items()})


def issue(  # pylint: disable=too-many-arguments
        severity, issue_code, tx_type, key, *, expression=None, http_status=422, extra=(), **values):
    """The Issue reporting message `key`, with its message id; raised, it fails the request with http_status."""
    return Issue(severity, issue_code, tx_type, text(key, **values), expression=expression,
                 message_id=MESSAGES[key].message_id, status=http_status, extra=extra)
