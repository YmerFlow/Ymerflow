import React, { useEffect, useState } from 'react';
import { Modal, Button } from 'react-bootstrap';
import * as yaml from 'js-yaml';

// Modal YAML editor for a process version. Mirrors WorkspaceCodeModal: serialise the
// version body (exactly what buildVersionBody() produces — parameters, resource requests,
// deadline, cluster, environment, tags) to YAML on open, let the user edit it, and apply
// the parsed result back into the ProcessEditor's state via onApply(). Submitting the
// edited version is left to the form's Submit button — Apply only touches editor state.
export default function ProcessCodeModal({ show, onHide, body, onApply }) {
  const [text, setText] = useState('');
  const [error, setError] = useState(null);

  // Re-serialise each time the modal opens so it reflects the current editor state (unsaved
  // slider/parameter edits included). lineWidth: -1 disables wrapping; noRefs avoids YAML
  // anchors so the body stays readable.
  useEffect(() => {
    if (show) {
      setText(yaml.dump(body, { indent: 2, noRefs: true, lineWidth: -1 }));
      setError(null);
    }
  }, [show]); // eslint-disable-line react-hooks/exhaustive-deps

  const handleApply = () => {
    let parsed;
    try {
      parsed = yaml.load(text);
    } catch (e) {
      setError(e.message); // keep modal open, show the YAML error
      return;
    }
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed) || !parsed.type) {
      setError('Version must be an object with at least a "type" field.');
      return;
    }
    onApply(parsed);
    onHide();
  };

  return (
    <Modal show={show} onHide={onHide} size="xl">
      <Modal.Header closeButton>
        <Modal.Title>Edit process version as code</Modal.Title>
      </Modal.Header>
      <Modal.Body>
        <textarea
          className="form-control"
          value={text}
          onChange={e => setText(e.target.value)}
          spellCheck={false}
          wrap="off"
          style={{
            height: '70vh',
            fontFamily: 'monospace',
            whiteSpace: 'pre',
            overflowWrap: 'normal',
          }}
        />
        {error && <div className="text-danger small mt-2">{error}</div>}
      </Modal.Body>
      <Modal.Footer className="justify-content-between">
        <small className="text-muted">
          Applies to the editor — press Submit to run.
        </small>
        <div>
          <Button variant="secondary" onClick={onHide} className="me-2">
            Cancel
          </Button>
          <Button variant="primary" onClick={handleApply}>
            Apply
          </Button>
        </div>
      </Modal.Footer>
    </Modal>
  );
}
