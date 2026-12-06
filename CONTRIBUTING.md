# Contributing to Valtoryn Warehouse Robotics

Thank you for considering contributing to Valtoryn Warehouse Robotics! This is an active engineering prototype for a modular autonomous warehouse robotics platform.

## Code of Conduct

Please read and follow the [Code of Conduct](CODE_OF_CONDUCT.md) to ensure a welcoming environment for all contributors.

## Project Status

This repository is a research and engineering prototype. The current baseline is ROS 2 Jazzy on Ubuntu 24.04 with Gazebo Harmonic. It has no demonstrated physical robot validation, no safety certification, and no production deployment claim.

See [IMPLEMENTATION_STATUS.md](docs/engineering/IMPLEMENTATION_STATUS.md) for the current verification evidence.

## Development Baseline

- **ROS 2 Jazzy** on **Ubuntu 24.04**
- **Gazebo Harmonic** for simulation
- Static/offline checks use **Python 3.12** in CI
- ROS/Gazebo integration should be tested in the supported environment

## Before Making a Change

1. Read the relevant architecture specification and the implementation-status document
2. Check open issues and recent commits so work does not duplicate or contradict an active change
3. Keep changes focused. Record significant dependency or architecture changes in an ADR before introducing them
4. Do not represent simulation, mock, or generated evidence as physical validation

## Local Validation

For documentation, configuration, facility, and Python changes, run the applicable checks:

```bash
python tools/check_docs.py
python tools/check_config.py
python tools/check_interfaces.py
```

## Making Changes

### Code Contributions

- Follow the existing code style and conventions in the repository
- Write meaningful commit messages following conventional commit style
- Include appropriate tests for new functionality
- Ensure all existing tests pass before submitting
- New modules or configs must have corresponding JSON schema validation

### Documentation Contributions

- Update README.md and WORK_PROGRESS.md with accurate setup and status information
- Add or improve examples in the documentation
- Clarify ambiguous sections in existing docs
- Add missing documentation for new features or configurations
- Ensure all relative links in documentation resolve correctly (checked by `check_docs.py`)
- Research documents must have required status header and evidence legend
- Every source citation [Rxxx-Sxx] must have a row in a research document's Sources table

### Bug Reports

- Use the issue template provided
- Include steps to reproduce the bug
- Specify the environment (OS, ROS 2 version, Gazebo version, etc.)
- Include relevant error messages and logs
- Distinguish between simulation evidence and physical validation

### Feature Requests

- Describe the problem you're trying to solve
- Explain why this feature would be valuable for the warehouse robotics platform
- Suggest possible implementation approaches
- Reference any related architecture decision records (ADRs)

## Pull Request Process

1. **Ensure your changes are well-tested** - Run the full test suite and all check scripts
2. **Update documentation** - If your changes affect functionality or status, update relevant docs
3. **Fill out the PR template** - Use the provided template when creating a pull request
4. **Address feedback** - Respond to maintainer comments and make requested changes
5. **Wait for CI** - Ensure all CI checks pass before the PR is merged

## License

By contributing to Valtoryn Warehouse Robotics, you agree that your contributions will be licensed under the project's license (see LICENSE file).

## Questions?

- Open an issue for general questions
- Contact the maintainers for direct communication regarding engineering prototype work
