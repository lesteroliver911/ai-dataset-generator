#!/usr/bin/env python3
"""
AI Training Dataset Generator
A configurable tool for generating high-quality training datasets for AI fine-tuning

This tool helps users create domain-specific training datasets by leveraging their 
knowledge base (PDFs, markdown files, etc.) to generate realistic scenarios and 
expert-level responses for fine-tuning language models.

Author: Open Source AI Community
License: MIT
"""

import os
import json
import fitz  # PyMuPDF for PDF processing
from pathlib import Path
from typing import List, Dict, Any, Optional, Union
import random
from datetime import datetime
from dotenv import load_dotenv
import logging
import time
import signal
import sys
import argparse

# Load environment variables
load_dotenv()

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler('dataset_generator.log'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

# Global variable to track graceful shutdown
_shutdown_requested = False

try:
    from agno.agent import Agent
    from agno.models.openai import OpenAIChat
    from agno.knowledge.markdown import MarkdownKnowledgeBase
    from agno.knowledge.pdf import PDFKnowledgeBase
    AGNO_AVAILABLE = True
except ImportError:
    AGNO_AVAILABLE = False
    logger.warning("Agno framework not found. Install with: pip install agno")

try:
    from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type
    TENACITY_AVAILABLE = True
except ImportError:
    TENACITY_AVAILABLE = False
    logger.warning("Tenacity not found. Retry logic disabled. Install with: pip install tenacity")

try:
    from tqdm import tqdm
    TQDM_AVAILABLE = True
except ImportError:
    TQDM_AVAILABLE = False
    logger.info("tqdm not found. Progress bars disabled. Install with: pip install tqdm")
    # Fallback tqdm that does nothing
    def tqdm(iterable, **kwargs):
        return iterable

from config import DatasetConfig, ConfigTemplates


def is_retryable_error(exception):
    """Determine if an exception is worth retrying"""
    # Don't retry on these errors
    non_retryable = (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
    )

    if isinstance(exception, non_retryable):
        return False

    # Retry on connection errors, timeouts, rate limits
    error_msg = str(exception).lower()
    retryable_keywords = ['timeout', 'rate limit', 'connection', 'temporarily', '429', '500', '502', '503', '504']

    return any(keyword in error_msg for keyword in retryable_keywords)


def retry_on_api_error(func):
    """Decorator for retrying API calls with exponential backoff (only retryable errors)"""
    if not TENACITY_AVAILABLE:
        return func

    @retry(
        stop=stop_after_attempt(4),
        wait=wait_exponential(multiplier=1, min=2, max=16),
        retry=retry_if_exception_type((Exception,)),
        reraise=True
    )
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except Exception as e:
            if is_retryable_error(e):
                logger.warning(f"Retryable API error, will retry: {e}")
                raise
            else:
                logger.error(f"Non-retryable error, failing immediately: {e}")
                raise

    return wrapper


def setup_signal_handlers():
    """Setup signal handlers for graceful shutdown"""
    def signal_handler(signum, frame):
        global _shutdown_requested
        logger.warning(f"\n⚠️ Shutdown signal received (signal {signum}). Finishing current scenario and saving checkpoint...")
        _shutdown_requested = True

    signal.signal(signal.SIGINT, signal_handler)  # Ctrl+C
    signal.signal(signal.SIGTERM, signal_handler)  # Kill command


class AIDatasetGenerator:
    """
    Configurable AI training dataset generator
    
    This class generates training datasets for fine-tuning by:
    1. Loading domain knowledge from various sources (PDF, markdown, text)
    2. Creating realistic scenarios based on the knowledge
    3. Generating expert-level responses for training
    4. Outputting in formats suitable for fine-tuning (JSONL, JSON)
    """
    
    def __init__(self, config: DatasetConfig, openai_api_key: Optional[str] = None, resume_from_checkpoint: bool = True):
        """
        Initialize the dataset generator

        Args:
            config: Configuration object defining the generation parameters
            openai_api_key: OpenAI API key (can also be set via environment variable)
            resume_from_checkpoint: If True, attempt to resume from checkpoint if available
        """
        self.config = config
        self.checkpoint_file = f"checkpoint_{config.domain_name.lower().replace(' ', '_')}.json"
        self.resume_from_checkpoint = resume_from_checkpoint

        # Set up OpenAI API key
        if openai_api_key:
            os.environ["OPENAI_API_KEY"] = openai_api_key
        elif not os.getenv("OPENAI_API_KEY"):
            raise ValueError("OpenAI API key must be provided either as parameter or OPENAI_API_KEY environment variable")

        if not AGNO_AVAILABLE:
            raise ImportError("Agno framework is required. Install with: pip install agno")

        # Validate knowledge base before proceeding
        self._validate_knowledge_base()

        # Initialize knowledge base
        self.knowledge_base = self._create_knowledge_base()

        # Create the AI agent
        self.agent = self._create_agent()

        logger.info(f"✅ AI Dataset Generator initialized for {config.domain_name}")
        logger.info(f"📚 Knowledge base loaded from {len(config.knowledge_sources)} source(s)")
        logger.info(f"🤖 Using model: {config.model_name}")

        # Estimate costs
        self._estimate_costs()

    def _create_agent(self):
        """Create a new AI agent instance"""
        return Agent(
            name=self.config.expert_role,
            model=OpenAIChat(
                id=self.config.model_name,
                temperature=self.config.temperature,
                max_tokens=self.config.max_tokens
            ),
            knowledge_base=self.knowledge_base,
            instructions=self.config.system_prompt_template,
            show_tool_calls=False,
            markdown=True
        )

    def _validate_knowledge_base(self):
        """Validate that knowledge base has actual content"""
        logger.info("🔍 Validating knowledge base...")

        total_files = 0
        total_size = 0
        empty_files = []

        for source in self.config.knowledge_sources:
            source_path = Path(source)

            if not source_path.exists():
                raise ValueError(f"Knowledge source not found: {source}")

            if source_path.is_file():
                files = [source_path]
            else:
                files = list(source_path.glob('*.pdf')) + list(source_path.glob('*.md')) + list(source_path.glob('*.txt'))

            for file in files:
                total_files += 1
                size = file.stat().st_size
                total_size += size

                if size < 100:  # Less than 100 bytes is likely empty/useless
                    empty_files.append(str(file))

        if total_files == 0:
            raise ValueError("No knowledge files found! Add PDFs, markdown, or text files to your knowledge base.")

        if total_size < 1000:  # Less than 1KB total
            raise ValueError(f"Knowledge base is too small ({total_size} bytes). Add more content to generate quality datasets.")

        if empty_files:
            logger.warning(f"⚠️ Found {len(empty_files)} empty/tiny files: {empty_files[:3]}")

        logger.info(f"✅ Knowledge base validated: {total_files} files, {total_size/1024:.1f} KB")

    def _estimate_costs(self):
        """Estimate API costs for the generation"""
        # Rough estimates based on GPT-4o-mini pricing
        # Input: $0.150 / 1M tokens, Output: $0.600 / 1M tokens
        # Average scenario: ~500 input + 1000 output tokens

        avg_tokens_per_scenario = 1500
        total_scenarios = self.config.num_scenarios
        estimated_tokens = avg_tokens_per_scenario * total_scenarios

        # Rough cost calculation (in dollars)
        estimated_cost = (estimated_tokens / 1_000_000) * 0.4  # Average cost

        logger.info(f"💰 Estimated cost: ${estimated_cost:.2f} for {total_scenarios} scenarios")
        logger.info(f"📊 Estimated tokens: ~{estimated_tokens:,}")

        if estimated_cost > 10:
            logger.warning(f"⚠️ Cost estimate is high (${estimated_cost:.2f}). Consider reducing num_scenarios.")
    
    def _create_knowledge_base(self):
        """Create knowledge base from configured sources"""
        logger.info("📚 Loading knowledge base...")

        # Collect all knowledge files
        knowledge_files = []
        for source in self.config.knowledge_sources:
            source_path = Path(source)

            if source_path.is_file():
                knowledge_files.append(str(source_path))
            elif source_path.is_dir():
                # Add all supported files in directory
                for ext in ['*.md', '*.pdf', '*.txt']:
                    knowledge_files.extend([str(f) for f in source_path.glob(ext)])

        if not knowledge_files:
            raise ValueError(f"No knowledge files found in sources: {self.config.knowledge_sources}")

        logger.info(f"📄 Found {len(knowledge_files)} knowledge file(s)")

        # Separate files by type
        pdf_files = [f for f in knowledge_files if f.endswith('.pdf')]
        markdown_files = [f for f in knowledge_files if f.endswith(('.md', '.markdown'))]
        text_files = [f for f in knowledge_files if f.endswith('.txt')]

        # Create appropriate knowledge base - prefer PDF if available
        if pdf_files and self.config.knowledge_type in ['pdf', 'auto']:
            logger.info(f"📑 Loading {len(pdf_files)} PDF file(s)")
            return PDFKnowledgeBase(
                sources=pdf_files,
                chunk_size=self.config.chunk_size,
                chunk_overlap=self.config.chunk_overlap
            )
        elif markdown_files:
            logger.info(f"📝 Loading {len(markdown_files)} Markdown file(s)")
            return MarkdownKnowledgeBase(
                sources=markdown_files,
                chunk_size=self.config.chunk_size,
                chunk_overlap=self.config.chunk_overlap
            )
        else:
            # Fallback to treating all as text
            logger.info(f"📄 Loading {len(knowledge_files)} text file(s)")
            return MarkdownKnowledgeBase(
                sources=knowledge_files,
                chunk_size=self.config.chunk_size,
                chunk_overlap=self.config.chunk_overlap
            )
    
    def _reset_agent_memory(self):
        """Reset agent conversation history to ensure scenario independence"""
        try:
            # Recreate the agent to clear conversation history
            self.agent = self._create_agent()
        except Exception as e:
            logger.warning(f"Could not reset agent memory: {e}")

    @retry_on_api_error
    def generate_scenario(self, scenario_type: str = "general") -> Dict[str, Any]:
        """
        Generate a single realistic scenario for the domain

        Args:
            scenario_type: Type of scenario to generate (e.g., "edge_case", "complex", "basic")

        Returns:
            Dictionary containing the scenario details
        """
        scenario_prompt = f"""
        {self.config.scenario_prompt_template}

        Create a {scenario_type} scenario for {self.config.task_description}.

        The scenario should:
        - Be realistic and detailed
        - Include all necessary context and information
        - Require knowledge from the knowledge base to assess correctly
        - Be different from previously generated scenarios

        Please provide the scenario in a structured format with:
        - Background/Context
        - Specific details relevant to assessment
        - Key factors that need evaluation
        """

        try:
            response = self.agent.run(scenario_prompt)
            return {
                "type": scenario_type,
                "content": response.content,
                "timestamp": datetime.now().isoformat()
            }
        except Exception as e:
            logger.error(f"⚠️ Error generating scenario: {e}")
            raise
    
    @retry_on_api_error
    def generate_response(self, scenario: str) -> Dict[str, Any]:
        """
        Generate expert response to a scenario

        Args:
            scenario: The scenario to respond to

        Returns:
            Dictionary containing the expert response
        """
        full_prompt = f"""
        SCENARIO:
        {scenario}

        QUESTION: {self.config.user_query_template}
        """

        try:
            response = self.agent.run(full_prompt)
            return {
                "content": response.content,
                "timestamp": datetime.now().isoformat(),
                "model_used": self.config.model_name
            }
        except Exception as e:
            logger.error(f"⚠️ Error generating response: {e}")
            raise
    
    def generate_training_pair(self, scenario_type: str = "general") -> Optional[Dict[str, Any]]:
        """
        Generate a complete training pair (scenario + expert response)

        Args:
            scenario_type: Type of scenario to generate

        Returns:
            Complete training pair ready for fine-tuning
        """
        # Reset agent memory to ensure independence between scenarios
        self._reset_agent_memory()

        try:
            # Generate scenario
            scenario_data = self.generate_scenario(scenario_type)
            if not scenario_data:
                return None

            scenario_content = scenario_data["content"]

            # Generate expert response
            response_data = self.generate_response(scenario_content)
            if not response_data:
                return None

            # Validate the training pair
            if not self._validate_training_pair(scenario_content, response_data["content"]):
                logger.warning("Training pair failed validation, skipping...")
                return None

            # Format for training
            training_pair = {
                "messages": [
                    {
                        "role": "user",
                        "content": f"{scenario_content}\n\nQUESTION: {self.config.user_query_template}"
                    },
                    {
                        "role": "assistant",
                        "content": response_data["content"]
                    }
                ],
                "metadata": {
                    "scenario_type": scenario_type,
                    "domain": self.config.domain_name,
                    "generated_at": datetime.now().isoformat(),
                    "model": self.config.model_name
                }
            }

            return training_pair
        except Exception as e:
            logger.error(f"Failed to generate training pair: {e}")
            return None

    def _validate_training_pair(self, scenario: str, response: str) -> bool:
        """Validate that a training pair meets quality standards"""
        # Check minimum lengths
        if len(scenario) < 50:
            logger.warning("Scenario too short")
            return False

        if len(response) < 100:
            logger.warning("Response too short")
            return False

        # Check for empty or error responses
        error_indicators = ["error", "cannot", "unable to", "i don't have"]
        if any(indicator in response.lower()[:100] for indicator in error_indicators):
            logger.warning("Response appears to be an error message")
            return False

        return True
    
    def generate_dataset(self, scenario_types: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """
        Generate a complete training dataset

        Args:
            scenario_types: List of scenario types to generate. If None, uses default mix.

        Returns:
            List of training pairs
        """
        if scenario_types is None:
            # Default mix of scenario types
            scenario_types = (
                ["basic"] * (self.config.num_scenarios // 3) +
                ["complex"] * (self.config.num_scenarios // 3) +
                ["edge_case"] * (self.config.num_scenarios // 3) +
                ["general"] * (self.config.num_scenarios % 3)
            )

        # Try to load checkpoint
        dataset, raw_scenarios, start_index = self._load_checkpoint()

        logger.info(f"🚀 Generating {self.config.num_scenarios} training pairs...")
        if start_index > 0:
            logger.info(f"📂 Resuming from checkpoint at {start_index}/{self.config.num_scenarios}")

        failed_count = 0
        max_failures = 10  # Stop if too many consecutive failures

        # Create progress bar if tqdm available
        scenario_iterator = enumerate(scenario_types[:self.config.num_scenarios], 1)
        if TQDM_AVAILABLE:
            scenario_iterator = tqdm(
                scenario_iterator,
                total=self.config.num_scenarios,
                desc="Generating scenarios",
                initial=start_index,
                unit="pair"
            )

        for i, scenario_type in scenario_iterator:
            if i <= start_index:
                continue  # Skip already generated

            # Check for shutdown signal
            global _shutdown_requested
            if _shutdown_requested:
                logger.warning(f"⚠️ Shutdown requested. Saving progress at {i-1}/{self.config.num_scenarios}...")
                self._save_checkpoint(dataset, raw_scenarios, i-1)
                logger.info(f"✅ Checkpoint saved. Run again to resume from scenario {i}")
                break

            logger.debug(f"📝 Generating pair {i}/{self.config.num_scenarios} ({scenario_type})...")

            training_pair = self.generate_training_pair(scenario_type)
            if training_pair:
                dataset.append(training_pair)
                failed_count = 0  # Reset failure counter

                if self.config.include_raw_scenarios:
                    raw_scenarios.append({
                        "id": i,
                        "type": scenario_type,
                        "scenario": training_pair["messages"][0]["content"],
                        "response": training_pair["messages"][1]["content"],
                        "metadata": training_pair["metadata"]
                    })

                # Save checkpoint after each successful generation
                self._save_checkpoint(dataset, raw_scenarios, i)
            else:
                logger.warning(f"⚠️ Failed to generate pair {i}")
                failed_count += 1

                if failed_count >= max_failures:
                    logger.error(f"❌ Too many consecutive failures ({max_failures}). Stopping generation.")
                    break

        logger.info(f"✅ Generated {len(dataset)} training pairs")

        # Save final datasets
        self._save_dataset(dataset, raw_scenarios)

        # Clean up checkpoint
        self._cleanup_checkpoint()

        return dataset

    def _load_checkpoint(self) -> tuple:
        """Load checkpoint if it exists"""
        if not self.resume_from_checkpoint or not Path(self.checkpoint_file).exists():
            return [], [], 0

        try:
            with open(self.checkpoint_file, 'r') as f:
                checkpoint = json.load(f)

            dataset = checkpoint.get('dataset', [])
            raw_scenarios = checkpoint.get('raw_scenarios', [])
            index = checkpoint.get('index', 0)

            logger.info(f"📂 Loaded checkpoint: {index} scenarios completed")
            return dataset, raw_scenarios, index
        except Exception as e:
            logger.warning(f"Failed to load checkpoint: {e}")
            return [], [], 0

    def _save_checkpoint(self, dataset: List, raw_scenarios: List, index: int):
        """Save progress checkpoint"""
        try:
            checkpoint = {
                'dataset': dataset,
                'raw_scenarios': raw_scenarios,
                'index': index,
                'timestamp': datetime.now().isoformat()
            }

            with open(self.checkpoint_file, 'w') as f:
                json.dump(checkpoint, f, indent=2)

            logger.debug(f"💾 Checkpoint saved at {index}")
        except Exception as e:
            logger.warning(f"Failed to save checkpoint: {e}")

    def _cleanup_checkpoint(self):
        """Remove checkpoint file after successful completion"""
        try:
            if Path(self.checkpoint_file).exists():
                Path(self.checkpoint_file).unlink()
                logger.info("🗑️ Checkpoint cleaned up")
        except Exception as e:
            logger.warning(f"Failed to cleanup checkpoint: {e}")
    
    def _check_file_writable(self, filepath: str) -> bool:
        """Check if we can write to a file location"""
        try:
            # Check if directory exists and is writable
            directory = Path(filepath).parent
            if not directory.exists():
                directory.mkdir(parents=True, exist_ok=True)

            # Try to create/open the file
            with open(filepath, 'a'):
                pass
            return True
        except (PermissionError, OSError) as e:
            logger.error(f"Cannot write to {filepath}: {e}")
            return False

    def _get_unique_filename(self, base_path: str) -> str:
        """Get a unique filename, appending counter if file exists"""
        path = Path(base_path)
        if not path.exists():
            return base_path

        # File exists, add counter
        counter = 1
        while True:
            new_name = f"{path.stem}_{counter}{path.suffix}"
            new_path = path.parent / new_name
            if not new_path.exists():
                logger.info(f"File {base_path} exists, using {new_path} instead")
                return str(new_path)
            counter += 1

    def _save_dataset(self, dataset: List[Dict[str, Any]], raw_scenarios: List[Dict[str, Any]]):
        """Save the generated dataset to files with error handling"""
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

        try:
            # Save main training dataset
            if self.config.output_format.lower() == "jsonl":
                output_file = f"{self.config.output_prefix}_{timestamp}.jsonl"
            else:
                output_file = f"{self.config.output_prefix}_{timestamp}.json"

            # Ensure unique filename
            output_file = self._get_unique_filename(output_file)

            # Check if writable
            if not self._check_file_writable(output_file):
                raise PermissionError(f"Cannot write to {output_file}")

            # Write dataset
            if self.config.output_format.lower() == "jsonl":
                with open(output_file, 'w') as f:
                    for item in dataset:
                        f.write(json.dumps(item) + '\n')
            else:
                with open(output_file, 'w') as f:
                    json.dump(dataset, f, indent=2)

            logger.info(f"💾 Training dataset saved to: {output_file}")

            # Save raw scenarios if requested
            if self.config.include_raw_scenarios and raw_scenarios:
                raw_file = self._get_unique_filename(f"{self.config.output_prefix}_raw_scenarios_{timestamp}.json")
                with open(raw_file, 'w') as f:
                    json.dump(raw_scenarios, f, indent=2)
                logger.info(f"💾 Raw scenarios saved to: {raw_file}")

            # Save configuration
            config_file = self._get_unique_filename(f"config_{timestamp}.json")
            from dataclasses import asdict
            with open(config_file, 'w') as f:
                json.dump(asdict(self.config), f, indent=2)
            logger.info(f"💾 Configuration saved to: {config_file}")

        except (IOError, OSError, PermissionError) as e:
            logger.error(f"Failed to save dataset: {e}")
            # Try to save to a backup location
            backup_file = f"backup_dataset_{timestamp}.json"
            try:
                with open(backup_file, 'w') as f:
                    json.dump(dataset, f, indent=2)
                logger.warning(f"⚠️ Saved backup to: {backup_file}")
            except Exception as backup_error:
                logger.critical(f"Failed to save backup: {backup_error}")
                raise


def parse_arguments():
    """Parse command line arguments"""
    parser = argparse.ArgumentParser(
        description="AI Training Dataset Generator - Generate high-quality training datasets for fine-tuning",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Generate 25 medical compliance scenarios
  python ai_dataset_generator.py --domain medical --num-scenarios 25

  # Custom domain with specific knowledge base
  python ai_dataset_generator.py --knowledge-path ./my_docs --num-scenarios 10 --output my_dataset

  # Dry run to estimate costs
  python ai_dataset_generator.py --domain medical --dry-run

  # Resume from checkpoint
  python ai_dataset_generator.py --domain medical --resume

For more information, see README.md
        """
    )

    parser.add_argument(
        '--domain',
        type=str,
        choices=['medical', 'legal', 'financial', 'safety', 'custom'],
        default='medical',
        help='Domain template to use (default: medical)'
    )

    parser.add_argument(
        '--knowledge-path',
        type=str,
        help='Path to knowledge base directory or file (overrides domain default)'
    )

    parser.add_argument(
        '--num-scenarios',
        type=int,
        default=10,
        help='Number of training scenarios to generate (default: 10)'
    )

    parser.add_argument(
        '--output',
        type=str,
        default='training_dataset',
        help='Output file prefix (default: training_dataset)'
    )

    parser.add_argument(
        '--model',
        type=str,
        default='gpt-4o-mini',
        help='OpenAI model to use (default: gpt-4o-mini)'
    )

    parser.add_argument(
        '--temperature',
        type=float,
        default=0.8,
        help='Model temperature 0-2 (default: 0.8)'
    )

    parser.add_argument(
        '--dry-run',
        action='store_true',
        help='Show configuration and cost estimate without generating'
    )

    parser.add_argument(
        '--no-resume',
        action='store_true',
        help='Start fresh, ignoring any existing checkpoint'
    )

    parser.add_argument(
        '--verbose',
        action='store_true',
        help='Enable verbose logging'
    )

    return parser.parse_args()


def main():
    """Main entry point with CLI argument support"""
    # Parse arguments
    args = parse_arguments()

    # Set logging level
    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    # Setup signal handlers for graceful shutdown
    setup_signal_handlers()

    # Select configuration template
    domain_map = {
        'medical': ConfigTemplates.medical_compliance,
        'legal': ConfigTemplates.legal_compliance,
        'financial': ConfigTemplates.financial_compliance,
        'safety': ConfigTemplates.safety_compliance,
    }

    if args.domain == 'custom':
        if not args.knowledge_path:
            logger.error("--knowledge-path is required when using --domain custom")
            sys.exit(1)
        config = DatasetConfig(
            domain_name="Custom",
            expert_role="Domain Expert",
            task_description="assessment based on domain knowledge",
            knowledge_sources=[args.knowledge_path],
            num_scenarios=args.num_scenarios,
            output_prefix=args.output,
            model_name=args.model,
            temperature=args.temperature
        )
    else:
        config = domain_map[args.domain]()
        config.num_scenarios = args.num_scenarios
        config.output_prefix = args.output
        config.model_name = args.model
        config.temperature = args.temperature

        if args.knowledge_path:
            config.knowledge_sources = [args.knowledge_path]

    # Display configuration
    logger.info("=" * 60)
    logger.info("🚀 AI Dataset Generator")
    logger.info("=" * 60)
    logger.info(f"Domain: {config.domain_name}")
    logger.info(f"Knowledge: {config.knowledge_sources}")
    logger.info(f"Scenarios: {config.num_scenarios}")
    logger.info(f"Model: {config.model_name}")
    logger.info(f"Output: {config.output_prefix}_*.jsonl")
    logger.info("=" * 60)

    if args.dry_run:
        logger.info("🔍 DRY RUN MODE - No actual generation")
        try:
            # Just validate and estimate
            generator = AIDatasetGenerator(config, resume_from_checkpoint=False)
            logger.info("✅ Configuration is valid")
            logger.info("💡 Remove --dry-run to start generation")
        except Exception as e:
            logger.error(f"❌ Configuration error: {e}")
            sys.exit(1)
        return

    # Generate dataset
    try:
        generator = AIDatasetGenerator(config, resume_from_checkpoint=not args.no_resume)
        dataset = generator.generate_dataset()

        logger.info("=" * 60)
        logger.info(f"✅ Successfully generated {len(dataset)} training pairs!")
        logger.info("=" * 60)
        logger.info("📖 Next steps:")
        logger.info("1. Review the generated .jsonl file")
        logger.info("2. Upload to OpenAI for fine-tuning")
        logger.info("3. Test your fine-tuned model")
        logger.info("=" * 60)

    except KeyboardInterrupt:
        logger.info("\n👋 Generation interrupted by user")
        sys.exit(0)
    except Exception as e:
        logger.error(f"❌ Generation failed: {e}", exc_info=args.verbose)
        sys.exit(1)


if __name__ == "__main__":
    main()
