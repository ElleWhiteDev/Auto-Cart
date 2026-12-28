# Changelog

All notable changes to Auto-Cart will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Shopping mode shows each item's aisle at the Kroger store last picked in Send to Kroger: the exact aisle for products you picked, and a best guess for everything else. The list is grouped by aisle
- Android home screen widget with the next seven days of dinners, set up from Household Settings through the free HTTP Shortcuts app
- Connection for Homestead, the family dashboard app: a code made in Household Settings lets it show and change that household's meals and pantry lists, and choose who's cooking
- More playful touches: a time-of-day greeting, kitchen chatter while recipes are read, a cart that rolls along the shopping progress bar, confetti for every dinner planned, a note when all seven are filled, and a friendly 404 page
- Playful touches shared with Nest Notes: rainbow ribbon, logo sparkle, colored weekdays, stars in dark mode, a surprise button in the footer, and confetti when a shopping list is finished
- Dark mode, with a System / Light / Dark picker under Profile > Appearance (saved per device)
- Weekly Sunday 7 PM (Eastern) email reminding household members to build next week's meal plan, with an opt-out toggle in Household Settings and the admin dashboard
- Comprehensive test suite with pytest
  - Unit tests for database models
  - Integration tests for HTTP routes
  - Service layer tests
  - Test fixtures and configuration
- Professional project documentation
  - LICENSE (MIT)
  - CONTRIBUTING.md with development guidelines
  - CODE_OF_CONDUCT.md
  - API_DOCUMENTATION.md with endpoint specifications
  - scripts/README.md for migration scripts
- Testing dependencies (pytest, pytest-cov, pytest-flask, pytest-mock)
- Code quality tools (black, flake8, mypy)
- .env.example template for environment configuration

### Changed
- Shopping mode no longer stops working after 50 check-offs in an hour, and keeps picking up household changes for the whole trip
- Alexa adds "pork and beef" as two separate items, while names like "mac and cheese" stay whole
- Organized project structure
  - Moved migration scripts to `/scripts` directory
  - Created `/tests` directory for test suite
- Updated README.md with testing instructions and coverage information
- Enhanced requirements.txt with testing and code quality dependencies

### Security
- Removed the `/admin/setup-admin` page, which let anyone make any account an admin without logging in. Use `scripts/make_admin.py` instead.

### Fixed
- Adding an item that is already checked off now makes a new line, instead of raising the quantity on the checked one, which was then deleted when shopping ended
- Mobile pantry list editing UI
  - Compact input fields for mobile screens
  - Enter key saves immediately from any field
  - Auto-save on blur (keyboard close)
  - Hidden save/cancel buttons on mobile for more space

## [1.0.0] - 2024-01-15

### Added
- Similar Recipes feature
  - AI-powered recipe matching based on pantry list ingredients
  - Modal UI with expandable recipe cards
  - Automatic meal plan integration
- Feature announcement email system
  - HTML email templates
  - Admin dashboard integration
- Multi-household support
  - Users can belong to multiple households
  - Household-scoped recipes and pantry lists
  - Role-based access (owners and members)
- Kroger API integration
  - OAuth 2.0 authentication
  - One-click cart population
  - Product search and location services
- AI-powered recipe extraction
  - OpenAI GPT integration
  - Automatic ingredient parsing
  - Smart quantity consolidation
- Meal planning system
  - Weekly calendar view
  - Multiple cook assignments per meal
  - Custom meals without recipes
  - Daily email summaries
- Pantry list management
  - Intelligent ingredient consolidation
  - Shopping mode with real-time updates
  - Email delivery
  - Editable quantities and names
- User authentication
  - Secure password hashing with bcrypt
  - Password reset functionality
  - Persistent login sessions
- Alexa integration
  - Voice-controlled pantry list management

### Security
- Bcrypt password hashing
- OAuth 2.0 for third-party authentication
- CSRF protection on forms
- SQL injection prevention via SQLAlchemy ORM
- XSS protection via Jinja2 auto-escaping

## [0.1.0] - Initial Development

### Added
- Basic Flask application structure
- SQLAlchemy database models
- User registration and login
- Recipe management
- Basic pantry list functionality

---

## Version History

- **1.0.0** - Production release with full feature set
- **0.1.0** - Initial development version

## Upgrade Notes

### Upgrading to 1.0.0
- Run database migrations in `/scripts` directory
- Update environment variables (see `.env.example`)
- Install new dependencies: `pip install -r requirements.txt`

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines on contributing to this project.

## License

This project is licensed under the MIT License - see [LICENSE](LICENSE) for details.
