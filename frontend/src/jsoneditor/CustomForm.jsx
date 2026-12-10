import React, { useEffect } from 'react';
import Form from '@rjsf/core';
import { getDefaultRegistry } from '@rjsf/core';
import CustomStringField from './CustomStringField';
import CustomNumberField from './CustomNumberField';
import ExpressionField from './ExpressionField';
import ButtonTemplates from './CustomButtonTemplates';
import CustomFieldTemplate from './CustomFieldTemplate';
import CustomObjectFieldTemplate, { TitleContext } from './CustomObjectFieldTemplate';
import CustomTitleFieldTemplate from './CustomTitleFieldTemplate';
import CustomDescriptionFieldTemplate from './CustomDescriptionFieldTemplate';

function CustomAnyOfField(props) {
  if (props.schema?.['x-format'] === 'expression') {
    return (
      <ExpressionField
        schema={props.schema}
        formData={props.formData}
        onChange={props.onChange}
        registry={props.registry}
        fieldPathId={props.fieldPathId}
      />
    );
  }
  const { fields } = getDefaultRegistry();
  // The union dropdown already labels the selected variant; tell that variant
  // object (rendered next) to drop its own duplicate heading.
  return (
    <TitleContext.Provider value={{ suppressTitle: true }}>
      <fields.AnyOfField {...props} />
    </TitleContext.Provider>
  );
}

export default function CustomForm(props) {
  useEffect(() => {
    window.formSchema = props.schema;
    window.formData = props.formData;
  }, [props.schema, props.formData]);
  const customFields = {
    StringField: CustomStringField,
    NumberField: CustomNumberField,
    AnyOfField: CustomAnyOfField,
  };

  const customTemplates = {
    ButtonTemplates: ButtonTemplates,
    FieldTemplate: CustomFieldTemplate,
    ObjectFieldTemplate: CustomObjectFieldTemplate,
    TitleFieldTemplate: CustomTitleFieldTemplate,
    DescriptionFieldTemplate: CustomDescriptionFieldTemplate
  };

  // Clean up undefined properties (removes undefined values left by anyOf switching)
  const cleanFormData = (data) => {
    if (!data) return data;

    // Deep clean - remove undefined/null properties
    const clean = (obj) => {
      if (Array.isArray(obj)) {
        return obj.map(clean);
      } else if (obj && typeof obj === 'object') {
        const cleaned = {};
        for (const [key, value] of Object.entries(obj)) {
          if (value !== undefined && value !== null) {
            cleaned[key] = clean(value);
          }
        }
        return cleaned;
      }
      return obj;
    };

    return clean(data);
  };

  // Wrap onSubmit to clean data before submission
  const handleSubmit = (e, nativeEvent) => {
    const cleanedData = cleanFormData(e.formData);
    const cleanedEvent = { ...e, formData: cleanedData };

    if (props.onSubmit) {
      props.onSubmit(cleanedEvent, nativeEvent);
    }
  };

  // Filter out misleading anyOf validation errors
  const transformErrors = (errors) => {
    // Group errors by path to detect anyOf failures
    const errorsByPath = {};
    errors.forEach(error => {
      const path = error.property || '';
      if (!errorsByPath[path]) errorsByPath[path] = [];
      errorsByPath[path].push(error);
    });

    // Filter errors: keep only the final anyOf error, not individual branch errors
    return errors.filter(error => {
      const path = error.property || '';

      // If this is an anyOf error at a specific path, keep it
      if (error.name === 'anyOf') {
        return true;
      }

      // If there's an anyOf error at this same path, this is a branch error - hide it
      const pathErrors = errorsByPath[path] || [];
      const hasAnyOfError = pathErrors.some(e => e.name === 'anyOf');
      if (hasAnyOfError) {
        return false;
      }

      // Keep all other errors
      return true;
    });
  };

  return <Form
    {...props}
    fields={customFields}
    templates={customTemplates}
    onSubmit={handleSubmit}
    transformErrors={props.transformErrors || transformErrors}
    // Don't pad/merge an array schema's `default` into existing formData
    // item-by-item. A field's array `default` (e.g. a pipeline `steps` schema's
    // bundled pipeline) must only seed a brand-new, absent field — never overlay
    // onto a loaded array when editing. Without this, RJSF merges default[i] into
    // the user's step[i], so each step ends up with two keys and fails every
    // single-key `additionalProperties:false` anyOf branch.
    experimental_defaultFormStateBehavior={
      props.experimental_defaultFormStateBehavior || { arrayMinItems: { populate: 'never' } }
    }
  />;
}
