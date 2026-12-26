/**
 * Auto-Cart Frontend Application
 * Modern, organized JavaScript for pantry list management
 */

// ============================================================================
// MODAL MANAGEMENT
// ============================================================================

const ModalManager = {
    /**
     * Open a modal by ID. Closes any other open modal first so only one
     * is ever visible at a time, regardless of how it was triggered.
     * @param {string} modalId - The ID of the modal to open
     */
    open(modalId) {
        const modal = document.getElementById(modalId);
        if (modal) {
            this.closeAll();
            modal.style.display = 'flex';
            modal.style.alignItems = 'center';
            modal.style.justifyContent = 'center';
            modal.style.padding = '1rem';
            modal.setAttribute('aria-hidden', 'false');
        } else {
            console.error(`Modal not found: ${modalId}`);
        }
    },

    /**
     * Close a modal by ID
     * @param {string} modalId - The ID of the modal to close
     */
    close(modalId) {
        const modal = document.getElementById(modalId);
        if (modal) {
            modal.style.display = 'none';
            modal.setAttribute('aria-hidden', 'true');
        }
    },

    /**
     * Close every modal. Used for "Cancel"/"Go Back" links and any
     * other action meant to leave no modal open.
     */
    closeAll() {
        document.querySelectorAll('.modal-container').forEach((modal) => {
            modal.style.display = 'none';
            modal.setAttribute('aria-hidden', 'true');
        });
    },

    /**
     * Initialize modal event listeners
     */
    init() {
        // Route every in-page modal-opening link through JS instead of
        // letting the browser jump the URL hash. Previously these links
        // only worked via CSS `:target`, which never closed a modal that
        // had been opened by the server-driven flow (ModalManager.open on
        // page load) - leaving it stuck visible until the backdrop was
        // clicked. Modal ids in this codebase go both ways ("modal-store"
        // and "email-modal"), so match on the target actually being a
        // modal rather than assuming a "#modal-" prefix.
        document.addEventListener('click', (e) => {
            const link = e.target.closest('a[href^="#"]');
            if (link) {
                const targetId = link.getAttribute('href').slice(1);
                const target = document.getElementById(targetId);
                if (target && target.classList.contains('modal-container')) {
                    e.preventDefault();
                    this.open(targetId);
                    return;
                }
                if (!target && targetId.startsWith('modal-')) {
                    // e.g. "#modal-closed" - a sentinel id that doesn't exist,
                    // used purely to mean "close everything".
                    e.preventDefault();
                    this.closeAll();
                    return;
                }
            }

            // Close modal when clicking outside
            if (e.target.classList.contains('modal-container')) {
                this.close(e.target.id);
            }
        });

        // Close modal on Escape key
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') {
                this.closeAll();
            }
        });

        // Support landing directly on a URL with a #modal-x fragment
        if (window.location.hash) {
            const targetId = window.location.hash.slice(1);
            if (document.getElementById(targetId)) {
                this.open(targetId);
            }
        }
    }
};

// Legacy function support
function openModal(modalId) {
    ModalManager.open(modalId);
}

function closeModal(modalId) {
    ModalManager.close(modalId);
}

// ============================================================================
// KROGER INTEGRATION
// ============================================================================

const KrogerAuth = {
    openAuth() {
        window.open('/authenticate', '_blank');
    }
};

// Legacy function support
function openKrogerAuth() {
    KrogerAuth.openAuth();
}

// ============================================================================
// UI UTILITIES
// ============================================================================

const UIUtils = {
    /**
     * Show a flash message to the user
     * @param {string} message - Message to display
     * @param {string} category - Message category (success, danger, warning, info)
     */
    showFlashMessage(message, category = 'info') {
        const flashDiv = document.createElement('div');
        flashDiv.className = `alert alert-${category}`;
        flashDiv.setAttribute('role', 'alert');
        flashDiv.innerHTML = message;

        // Find appropriate container
        const targetElement =
            document.querySelector('#user_form') ||
            document.querySelector('.grocery-list-content') ||
            document.querySelector('.container') ||
            document.body;

        targetElement.insertBefore(flashDiv, targetElement.firstChild);

        // Auto-dismiss after 5 seconds
        setTimeout(() => flashDiv.remove(), 5000);
    },

    /**
     * Set button loading state
     * @param {HTMLElement} button - Button element
     * @param {boolean} isLoading - Whether button should show loading state
     * @param {string} loadingText - Text to show when loading
     */
    setButtonLoading(button, isLoading, loadingText = 'Loading...') {
        if (isLoading) {
            button.dataset.originalText = button.innerHTML;
            button.disabled = true;
            button.innerHTML = `<span class="spinner-border spinner-border-sm" role="status"></span> ${loadingText}`;
        } else {
            button.disabled = false;
            button.innerHTML = button.dataset.originalText || button.innerHTML;
        }
    },

    /**
     * Populate form fields with data
     * @param {Object} data - Data object with field values
     */
    populateFormFields(data) {
        Object.entries(data).forEach(([fieldName, value]) => {
            const field = document.getElementById(fieldName);
            if (field && value) {
                field.value = value;
            }
        });
    }
};

// Legacy function support
function showFlashMessage(message, category) {
    UIUtils.showFlashMessage(message, category);
}

function populateFormFields(data) {
    UIUtils.populateFormFields(data);
}

// ============================================================================
// RECIPE MANAGEMENT
// ============================================================================

const RecipeManager = {
    /**
     * Extract recipe data from URL using AI
     */
    async extractRecipe() {
        const urlInput = document.getElementById('url');

        if (!urlInput) {
            UIUtils.showFlashMessage('Could not find URL input field', 'danger');
            return;
        }

        const url = urlInput.value.trim();
        if (!url) {
            UIUtils.showFlashMessage('Please enter a recipe URL first', 'warning');
            return;
        }

        const btn = document.getElementById('extract-ai-btn');
        const spinner = document.getElementById('extract-spinner');

        UIUtils.setButtonLoading(btn, true, 'Reading the recipe…');
        const stopChatter = Whimsy.chatter(btn, Whimsy.READING_LINES);
        if (spinner) spinner.classList.remove('d-none');

        try {
            const formData = new FormData();
            formData.append('url', url);

            const response = await fetch('/extract-recipe-form', {
                method: 'POST',
                body: formData
            });

            const result = await response.json();

            if (response.ok && result.success) {
                UIUtils.populateFormFields(result.data);
                UIUtils.showFlashMessage('Recipe extracted successfully! Review and edit as needed.', 'success');
            } else {
                UIUtils.showFlashMessage(result.error || 'Failed to extract recipe', 'danger');
            }
        } catch (error) {
            console.error('Recipe extraction error:', error);
            UIUtils.showFlashMessage('Network error. Please try again.', 'danger');
        } finally {
            stopChatter();
            UIUtils.setButtonLoading(btn, false);
            if (spinner) spinner.classList.add('d-none');
        }
    },

    /**
     * Standardize ingredients using AI
     */
    async standardizeIngredients() {
        const ingredientsField = document.getElementById('ingredients_text');

        if (!ingredientsField) {
            UIUtils.showFlashMessage('Could not find ingredients field', 'danger');
            return;
        }

        const ingredientsText = ingredientsField.value.trim();
        if (!ingredientsText) {
            UIUtils.showFlashMessage('Please enter some ingredients first', 'warning');
            return;
        }

        const btn = document.getElementById('standardize-btn');
        const spinner = document.getElementById('standardize-spinner');

        UIUtils.setButtonLoading(btn, true, 'Tidying up…');
        const stopChatter = Whimsy.chatter(btn, Whimsy.TIDYING_LINES);
        if (spinner) spinner.classList.remove('d-none');

        try {
            const formData = new FormData();
            formData.append('ingredients_text', ingredientsText);

            const response = await fetch('/standardize-ingredients', {
                method: 'POST',
                body: formData
            });

            const result = await response.json();

            if (response.ok && result.success) {
                ingredientsField.value = result.data.standardized_ingredients;
                UIUtils.showFlashMessage('Ingredients standardized successfully!', 'success');
            } else {
                UIUtils.showFlashMessage(result.error || 'Failed to standardize ingredients', 'danger');
            }
        } catch (error) {
            console.error('Ingredient standardization error:', error);
            UIUtils.showFlashMessage('Network error. Please try again.', 'danger');
        } finally {
            stopChatter();
            UIUtils.setButtonLoading(btn, false);
            if (spinner) spinner.classList.add('d-none');
        }
    },

    /**
     * Add a manual ingredient to the pantry list
     */
    async addManualIngredient(ingredientText) {
        if (!ingredientText || !ingredientText.trim()) {
            UIUtils.showFlashMessage('Please enter an ingredient', 'warning');
            return false;
        }

        try {
            const formData = new FormData();
            formData.append('ingredient_text', ingredientText.trim());

            const response = await fetch('/add_manual_ingredient', {
                method: 'POST',
                body: formData
            });

            const result = await response.json();

            if (result.success) {
                UIUtils.showFlashMessage(result.message, 'success');
                // Reload the page to show updated pantry list
                // Use a slight delay to ensure the flash message is visible
                setTimeout(() => {
                    window.location.reload();
                }, 100);
                return true;
            } else {
                UIUtils.showFlashMessage(result.error || 'Failed to add ingredient', 'danger');
                return false;
            }
        } catch (error) {
            console.error('Add ingredient error:', error);
            UIUtils.showFlashMessage('Network error. Please try again.', 'danger');
            return false;
        }
    },

    /**
     * Delete an ingredient from the pantry list
     */
    async deleteIngredient(ingredientId, listItem) {
        try {
            const formData = new FormData();
            formData.append('ingredient_id', ingredientId);

            const response = await fetch('/delete_ingredient', {
                method: 'POST',
                body: formData
            });

            const result = await response.json();

            if (result.success) {
                listItem.remove();
                if (result.message) {
                    UIUtils.showFlashMessage(result.message, 'success');
                }
                return true;
            } else {
                UIUtils.showFlashMessage(result.error || 'Failed to remove ingredient', 'danger');
                return false;
            }
        } catch (error) {
            console.error('Delete ingredient error:', error);
            UIUtils.showFlashMessage('Network error. Please try again.', 'danger');
            return false;
        }
    }
};

// ============================================================================
// WHIMSY (the playful bits shared with Nest Notes)
// ============================================================================

const Whimsy = {
    COLORS: ['#0b5cad', '#f0661c', '#ff5e7e', '#ffd43b', '#51cf66', '#339af0', '#845ef7'],
    FOODS: ['🍋', '🥕', '🍓', '🥑', '🧀', '🍞', '🥦', '🍪'],
    FORTUNES: [
        'A perfectly ripe avocado is in your future. 🥑',
        'You will pick the fastest checkout line. 🛒',
        'Someone else will do the dishes tonight. 🫧',
        'Leftovers will taste even better tomorrow. 🍲',
        'You already have garlic. You always have garlic. 🧄',
        'A tiny snack is a perfectly good plan. 🍪'
    ],
    READING_LINES: [
        'Skipping the life story…',
        'Scrolling past the ads…',
        'Finding the actual recipe…',
        'Counting the garlic cloves…',
        'Decoding “a pinch”…'
    ],
    TIDYING_LINES: [
        'Lining up the spices…',
        'Leveling the teaspoons…',
        'Alphabetizing nothing…',
        'Wiping down the counter…'
    ],
    CELEBRATE_KEY: 'celebrateListDone',

    random(min, max) { return min + Math.random() * (max - min); },
    pick(items) { return items[Math.floor(Math.random() * items.length)]; },
    reducedMotion() { return window.matchMedia('(prefers-reduced-motion: reduce)').matches; },

    toast(message) {
        let toast = document.querySelector('.fx-toast');
        if (!toast) {
            toast = document.createElement('output');
            toast.className = 'fx-toast';
            document.body.append(toast);
            toast.getBoundingClientRect(); // lets the first toast fade in too
        }
        toast.textContent = message;
        toast.classList.add('show');
        clearTimeout(this.toastTimer);
        this.toastTimer = setTimeout(() => toast.classList.remove('show'), 2800);
    },

    /** Add one effect element, animate it, then clean it up. */
    launch(className, x, y, keyframes, options, content = '') {
        let layer = document.querySelector('.fx-layer');
        if (!layer) {
            layer = document.createElement('div');
            layer.className = 'fx-layer';
            layer.setAttribute('aria-hidden', 'true');
            document.body.append(layer);
        }
        const piece = document.createElement('span');
        piece.className = `fx ${className}`;
        piece.textContent = content;
        piece.style.left = `${x}px`;
        piece.style.top = `${y}px`;
        layer.append(piece);
        piece.animate(keyframes, { fill: 'both', ...options }).finished
            .catch(() => {})
            .finally(() => piece.remove());
        return piece;
    },

    confetti(x = window.innerWidth / 2, y = window.innerHeight / 2) {
        for (let i = 0; i < 70; i++) {
            const dx = this.random(-260, 260);
            const spin = this.random(-720, 720);
            const piece = this.launch('fx-confetti', x, y, [
                { transform: 'translate(-50%, -50%) rotate(0deg)', opacity: 1 },
                { transform: `translate(${dx * 0.55}px, ${-this.random(120, 280)}px) rotate(${spin / 2}deg)`, opacity: 1, offset: 0.35 },
                { transform: `translate(${dx}px, ${this.random(320, 560)}px) rotate(${spin}deg)`, opacity: 0 }
            ], { duration: this.random(1500, 2400), easing: 'cubic-bezier(.2,.7,.4,1)' });
            piece.style.background = this.pick(this.COLORS);
        }
    },

    groceryRain() {
        for (let i = 0; i < 28; i++) {
            const sway = this.random(-60, 60);
            this.launch('fx-emoji', this.random(0, window.innerWidth), -40, [
                { transform: 'translateY(0) rotate(0deg)' },
                { transform: `translate(${sway}px, ${window.innerHeight + 80}px) rotate(${this.random(-90, 90)}deg)` }
            ], { duration: this.random(2200, 3800), delay: this.random(0, 900), easing: 'ease-in' }, this.pick(this.FOODS));
        }
    },

    surprise(button) {
        const fortune = () => this.toast(`🔮 ${this.pick(this.FORTUNES)}`);
        if (this.reducedMotion()) { fortune(); return; }
        const rect = button.getBoundingClientRect();
        this.pick([
            () => { this.confetti(rect.left + rect.width / 2, rect.top); this.toast('Woohoo! 🎉'); },
            () => { this.groceryRain(); this.toast("It's raining groceries! ☔"); },
            fortune
        ])();
    },

    /** Swap the text of a loading button every few seconds. Returns a stop function. */
    chatter(button, lines) {
        let next = 0;
        const timer = setInterval(() => {
            // The spinner stays put; only the text after it changes
            if (button.lastChild) button.lastChild.textContent = ` ${lines[next++ % lines.length]}`;
        }, 2600);
        return () => clearInterval(timer);
    },

    /** Uses the visitor's own clock, so it's right in every time zone. */
    greet() {
        const el = document.getElementById('home-greeting');
        if (!el) return;
        const hour = new Date().getHours();
        let hello = '🌙 Midnight snack';
        if (hour >= 5 && hour < 12) hello = '🍳 Good morning';
        else if (hour >= 12 && hour < 17) hello = '🥪 Good afternoon';
        else if (hour >= 17 && hour < 22) hello = '🍝 Good evening';
        el.textContent = `${hello}, ${el.dataset.name}${hello.includes('snack') ? '?' : '!'} `;
    },

    /** Shopping mode reloads after each tick, so roll the cart on from where it last was. */
    rollCart() {
        const track = document.querySelector('.cart-track');
        if (!track) return;
        const key = `cartProgress:${track.dataset.listId}`;
        const now = track.style.getPropertyValue('--pct');
        let before = null;
        try {
            before = sessionStorage.getItem(key);
            sessionStorage.setItem(key, now);
        } catch (e) { /* storage blocked: the cart just starts in place */ }
        if (before === null || before === now || this.reducedMotion()) return;
        track.classList.add('is-parked');
        track.style.setProperty('--pct', before);
        track.getBoundingClientRect();
        track.classList.remove('is-parked');
        track.style.setProperty('--pct', now);
    },

    /** Show the meal plan's note when all seven dinners are filled. */
    checkDinners() {
        const note = document.getElementById('dinners-done');
        if (!note) return;
        const dinners = [...document.querySelectorAll('.desktop-view .meal-drop-zone[data-meal-type="dinner"]')];
        note.hidden = !(dinners.length === 7 && dinners.every(zone => zone.querySelector('.meal-card')));
    },

    /** Confetti for every dinner that lands on the plan. */
    dinnerPlanned() {
        if (!this.reducedMotion()) this.confetti();
    },

    /** Shopping mode reloads after each tick, so the party waits for the next page. */
    queueListDone() {
        try { sessionStorage.setItem(this.CELEBRATE_KEY, '1'); } catch (e) { /* storage blocked: no confetti */ }
    },

    init() {
        const button = document.getElementById('surprise-btn');
        if (button) button.addEventListener('click', () => this.surprise(button));
        this.greet();
        this.rollCart();
        this.checkDinners();
        // Set by the server on the first page view after a dinner is added
        if (document.querySelector('[data-dinner-planned]')) this.dinnerPlanned();

        let listDone = false;
        try {
            listDone = sessionStorage.getItem(this.CELEBRATE_KEY) === '1';
            sessionStorage.removeItem(this.CELEBRATE_KEY);
        } catch (e) { /* storage blocked */ }
        if (listDone) {
            if (!this.reducedMotion()) this.confetti();
            this.toast('Everything is in the cart! 🎉');
        }
    }
};

// ============================================================================
// APPLICATION INITIALIZATION
// ============================================================================

/**
 * Initialize the application when DOM is ready
 */
document.addEventListener('DOMContentLoaded', () => {
    // Initialize modal manager
    ModalManager.init();
    Whimsy.init();

    // Recipe extraction button
    const extractBtn = document.getElementById('extract-ai-btn');
    if (extractBtn) {
        extractBtn.addEventListener('click', () => RecipeManager.extractRecipe());
    }

    // Ingredient standardization button
    const standardizeBtn = document.getElementById('standardize-btn');
    if (standardizeBtn) {
        standardizeBtn.addEventListener('click', () => RecipeManager.standardizeIngredients());
    }

    // Manual ingredient form - handled by inline onsubmit handler in template
    // This ensures the handler is attached before any user interaction

    // Delete ingredient functionality
    const deleteIngredientBtns = document.querySelectorAll('.delete-ingredient-btn');
    deleteIngredientBtns.forEach(btn => {
        btn.addEventListener('click', async function() {
            const ingredientId = this.getAttribute('data-ingredient-id');
            const listItem = this.closest('li');

            UIUtils.setButtonLoading(this, true, '...');

            const success = await RecipeManager.deleteIngredient(ingredientId, listItem);

            if (!success) {
                UIUtils.setButtonLoading(this, false);
            }
        });
    });
});
