// static/js/listing_form.js
// Client-side thumbnail previews for the multi-photo <input> on the
// submit-listing page. The actual upload is still a normal multipart form
// submit (see listings/views.py::submit_listing_view reading
// request.FILES.getlist("photos")) -- this file only makes the selection
// visible before the user hits submit, and lets them drop individual
// photos from the selection without re-picking everything.
(function () {
  const input = document.getElementById("photos");
  const previewGrid = document.getElementById("photo-previews");
  if (!input || !previewGrid) return;

  // Holds the *current* set of files as a real array, since a native
  // FileList can't have individual items removed -- every change here
  // gets written back into input.files via a fresh DataTransfer.
  let selected = [];

  function renderPreviews() {
    previewGrid.innerHTML = "";
    selected.forEach((file, index) => {
      const thumb = document.createElement("div");
      thumb.className = "thumb";

      const img = document.createElement("img");
      img.src = URL.createObjectURL(file);
      img.onload = () => URL.revokeObjectURL(img.src);
      thumb.appendChild(img);

      const removeBtn = document.createElement("button");
      removeBtn.type = "button";
      removeBtn.className = "remove";
      removeBtn.setAttribute("aria-label", "Remove photo");
      removeBtn.textContent = "×";
      removeBtn.addEventListener("click", (event) => {
        event.preventDefault();
        selected.splice(index, 1);
        syncInputFiles();
        renderPreviews();
      });
      thumb.appendChild(removeBtn);

      previewGrid.appendChild(thumb);
    });
  }

  function syncInputFiles() {
    const transfer = new DataTransfer();
    selected.forEach((file) => transfer.items.add(file));
    input.files = transfer.files;
  }

  input.addEventListener("change", () => {
    selected = selected.concat(Array.from(input.files));
    syncInputFiles();
    renderPreviews();
  });
})();
